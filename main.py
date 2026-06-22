import asyncio
import html
import logging
import datetime
import os
import re
from email.message import EmailMessage
import smtplib
from aiogram import Bot, Dispatcher, types, F
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, Message, CallbackQuery, BotCommand
from aiogram.filters import Command
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import FSInputFile
from app import sql
from app.sqlite_storage import SQLiteStorage
import config
from faq import FAQ_CONTENT


def _format_duration(seconds: float) -> str:
    """Форматирует продолжительность в человекочитаемый вид: 'X ч Y мин' или 'менее минуты'."""
    total_minutes = int(seconds // 60)
    if total_minutes < 1:
        return "менее минуты"
    hours = total_minutes // 60
    minutes = total_minutes % 60
    if hours == 0:
        return f"{minutes} мин"
    if minutes == 0:
        return f"{hours} ч"
    return f"{hours} ч {minutes} мин"


async def _notify_admins(text: str, keyboard=None, media_type: str = None, file_id: str = None, media_caption: str = "") -> None:
    """Отправляет уведомление всем администраторам из config.ADMIN_USERS."""
    for admin_id in config.ADMIN_USERS:
        await bot.send_message(admin_id, text, reply_markup=keyboard, parse_mode="HTML")
        if media_type and file_id:
            await _send_media(admin_id, media_type, file_id, caption=media_caption)


def _cancel_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура с кнопкой отмены текущего действия."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_fsm")]
    ])


# --- Список компаний и клавиатуры для выбора компании ---

COMPANIES_PAGE_SIZE = 3  # по 3 компании на страницу


def get_company_keyboard(page: int = 1):
    """
    Возвращает текст и inline‑клавиатуру для выбора компании
    с постраничной навигацией.
    """
    companies = sql.get_all_companies()
    total = len(companies)
    if total == 0:
        text = "Список компаний пока пуст."
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="my_company")]
        ])
        return text, keyboard

    # расчёт среза компаний для текущей страницы
    start_index = (page - 1) * COMPANIES_PAGE_SIZE
    end_index = start_index + COMPANIES_PAGE_SIZE
    page_companies = companies[start_index:end_index]

    # текст сообщения
    text_lines = [f"<b>Выберите компанию (страница {page})</b>\n"]
    text_lines.append("Нажмите на нужную компанию из списка ниже:")
    text = "\n".join(text_lines)

    # кнопки с компаниями
    keyboard_rows = []
    for company in page_companies:
        keyboard_rows.append([
            InlineKeyboardButton(
                text=company,
                callback_data=f"company_select:{company}"
            )
        ])

    # навигация по страницам
    nav_row = []
    if start_index > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="⬅️ Назад",
                callback_data=f"company_page:{page - 1}"
            )
        )
    if end_index < total:
        nav_row.append(
            InlineKeyboardButton(
                text="➡️ Вперёд",
                callback_data=f"company_page:{page + 1}"
            )
        )
    if nav_row:
        keyboard_rows.append(nav_row)

    # отдельная кнопка вернуться в меню "Моя компания"
    keyboard_rows.append(
        [InlineKeyboardButton(text="🏠 Вернуться", callback_data="my_company")]
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_rows)
    return text, keyboard


# Настройка логирования
logging.basicConfig(level=logging.INFO)

# Создание бота и диспетчера
bot = Bot(token=config.BOT_TOKEN)
storage = SQLiteStorage("app/fsm_storage.db")
dp = Dispatcher(storage=storage)

# --- Вспомогательные функции для работы с вложениями ---

def _extract_media(message: Message) -> tuple:
    """Возвращает (media_type, file_id) или (None, None) если вложений нет."""
    if message.photo:
        return "photo", message.photo[-1].file_id
    if message.document:
        return "document", message.document.file_id
    return None, None


async def _send_media(chat_id: int, media_type: str, file_id: str, caption: str = "") -> None:
    """Отправляет медиа по file_id в указанный чат."""
    if media_type == "photo":
        await bot.send_photo(chat_id, photo=file_id, caption=caption, parse_mode="HTML")
    elif media_type == "document":
        await bot.send_document(chat_id, document=file_id, caption=caption, parse_mode="HTML")


# Создание таблиц в базе данных SQLite
sql.create_tables()

# --- Авторизация по почте ---

_domains_env = os.getenv("ALLOWED_EMAIL_DOMAINS", "")
ALLOWED_EMAIL_DOMAINS = {d.strip().lower() for d in _domains_env.split(",") if d.strip()}

EMAIL_CODE_TTL_MINUTES = 10
EMAIL_CODE_MAX_ATTEMPTS = 5
EMAIL_CODE_LENGTH = 6

AUTH_ENABLED = os.getenv("HELPDESK_AUTH_ENABLED", "1").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

TEST_AUTH_CODE = os.getenv("HELPDESK_TEST_AUTH_CODE", "").strip()


def is_user_authorized(tg_id: int) -> bool:
    user = sql.get_user_by_id(tg_id)
    return bool(user and user.get("email_verified") == 1)


def _is_test_auth_code(code: str) -> bool:
    """
    Тестовый обход авторизации по единому 12-символьному коду.
    Включается только если задан HELPDESK_TEST_AUTH_CODE.
    """
    if not TEST_AUTH_CODE:
        return False
    raw = (code or "").strip()
    # Разрешаем только 12 символов (буквы/цифры), чтобы случайные фразы не срабатывали
    if not re.fullmatch(r"[A-Za-z0-9]{12}", raw):
        return False
    return raw == TEST_AUTH_CODE


def auth_menu(tg_id: int):
    user = sql.get_user_by_id(tg_id) or {}
    email = user.get("email")
    email_verified = user.get("email_verified") == 1

    if email_verified:
        text = (
            "<b>✅ Авторизация выполнена</b>\n\n"
            f"<b>Почта:</b> <code>{email}</code>\n\n"
            "Теперь вам доступно создание и просмотр заявок."
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🧑‍💻 Главное меню", callback_data="main_menu")]
        ])
        return text, keyboard

    email_line = f"<b>Почта:</b> <code>{email}</code>\n\n" if email else ""
    text = (
        "<b>🔐 Авторизация</b>\n\n"
        "Чтобы пользоваться HelpDesk, подтвердите корпоративную почту.\n\n"
        f"{email_line}"
        "Шаги:\n"
        "1) Укажите почту\n"
        "2) Получите код на почту\n"
        "3) Введите код в боте"
    )
    keyboard_rows = [
        [InlineKeyboardButton(text="📧 Указать почту", callback_data="auth_set_email")],
        [InlineKeyboardButton(text="🔐 Ввести код", callback_data="auth_enter_code")],
        [InlineKeyboardButton(text="🔁 Отправить код ещё раз", callback_data="auth_resend_code")],
    ]
    keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_rows)
    return text, keyboard


def _normalize_email(raw: str) -> str:
    return raw.strip().lower()


def _is_email_allowed(email: str) -> bool:
    if "@" not in email:
        return False
    local, domain = email.rsplit("@", 1)
    if not local or not domain:
        return False
    if domain.lower() not in ALLOWED_EMAIL_DOMAINS:
        return False
    # базовая проверка формата
    return bool(re.fullmatch(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}", email))


def _smtp_config() -> dict:
    return {
        "host": os.getenv("SMTP_HOST", "").strip(),
        "port": int(os.getenv("SMTP_PORT", "587").strip() or "587"),
        "user": os.getenv("SMTP_USER", "").strip(),
        "password": os.getenv("SMTP_PASS", "").strip(),
        "from": os.getenv("SMTP_FROM", "").strip(),
        "tls": os.getenv("SMTP_TLS", "1").strip() not in ("0", "false", "False"),
        "ssl": os.getenv("SMTP_SSL", "0").strip() in ("1", "true", "True"),
    }


def _send_email_sync(to_email: str, subject: str, body: str) -> None:
    cfg = _smtp_config()
    if not cfg["host"] or not cfg["from"]:
        raise RuntimeError("SMTP не настроен (SMTP_HOST/SMTP_FROM).")

    msg = EmailMessage()
    msg["From"] = cfg["from"]
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    if cfg["ssl"]:
        with smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=15) as server:
            if cfg["user"]:
                server.login(cfg["user"], cfg["password"])
            server.send_message(msg)
        return

    with smtplib.SMTP(cfg["host"], cfg["port"], timeout=15) as server:
        if cfg["tls"]:
            server.starttls()
        if cfg["user"]:
            server.login(cfg["user"], cfg["password"])
        server.send_message(msg)


async def send_verification_email(to_email: str, code: str) -> None:
    subject = "HelpDesk: код подтверждения"
    body = (
        "Здравствуйте!\n\n"
        "Ваш код подтверждения для HelpDesk:\n\n"
        f"{code}\n\n"
        f"Код действует {EMAIL_CODE_TTL_MINUTES} минут.\n"
        "Если вы не запрашивали код, просто игнорируйте это письмо.\n"
    )
    await asyncio.to_thread(_send_email_sync, to_email, subject, body)


async def issue_email_code(tg_id: int, email: str) -> str:
    code = sql.generate_verification_code(EMAIL_CODE_LENGTH)
    salt = os.getenv("EMAIL_CODE_SALT", "")
    code_hash = sql.hash_verification_code(code, salt)

    now = sql.parse_to_moscow_naive(None)
    expires = now + datetime.timedelta(minutes=EMAIL_CODE_TTL_MINUTES)
    sql.upsert_email_verification(
        tg_id=tg_id,
        email=email,
        code_hash=code_hash,
        expires_at=expires.strftime("%Y-%m-%d %H:%M:%S"),
        created_at=now.strftime("%Y-%m-%d %H:%M:%S"),
    )
    await send_verification_email(email, code)
    return code


# Состояния для FSM
class UserStates(StatesGroup):
    waiting_for_company_address = State()
    waiting_for_company_inn = State()
    waiting_for_company_phone = State()
    waiting_for_ticket_message = State()
    waiting_for_user_reply_to_ticket = State()
    waiting_for_admin_reply_to_ticket = State()
    waiting_for_completion_comment = State()
    waiting_for_reopen_reason = State()
    waiting_for_email = State()
    waiting_for_email_code = State()


@dp.message(Command("start"))
async def send_start(message: Message, state: FSMContext):
    user_id = message.from_user.id
    moscow_dt = sql.parse_to_moscow_naive(message.date)
    data_reg = moscow_dt.strftime("%Y-%m-%d %H:%M:%S")
    user = sql.get_user_by_id(user_id)

    if not user:
        user_info = {
            'tg_id': user_id,
            'data_reg': data_reg,
            'organization': "Нет данных",
            'organization_adress': "Нет данных",
            'organization_inn': "Нет данных",
            'organization_phone': "Нет данных",
            'history_ticket': "",
            'data_ticket': "",
            'user_name': ""
        }
        sql.add_user(**user_info)
        if AUTH_ENABLED:
            # Сразу отправляем в авторизацию
            text, keyboard = auth_menu(user_id)
            await message.answer(text, reply_markup=keyboard, parse_mode="HTML")
            await state.set_state(None)
        else:
            text_no_user = f"Добро пожаловать в HelpDesk компании <b>{config.COMPANY_NAME}</b>! Для работы в сервисе необходимо заполнить данные."
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🏢 Моя компания", callback_data="my_company")]
            ])
            await message.answer(text_no_user, reply_markup=keyboard, parse_mode="HTML")
            await state.set_state(None)
    else:
        if AUTH_ENABLED:
            # Если почта не подтверждена — показываем только авторизацию
            if not is_user_authorized(user_id):
                text, keyboard = auth_menu(user_id)
                await message.answer(text, reply_markup=keyboard, parse_mode="HTML")
                await state.set_state(None)
                return

        text, keyboard = main_menu(user_id)
        await message.answer(text, reply_markup=keyboard, parse_mode="HTML")
        await state.set_state(None)


@dp.message(Command("testauth"))
async def test_auth(message: Message, state: FSMContext):
    """
    Тестовая авторизация: /testauth <12-символьный_код>
    Код задаётся через HELPDESK_TEST_AUTH_CODE.
    """
    if not AUTH_ENABLED:
        await message.reply("Авторизация отключена.", parse_mode="HTML")
        await state.set_state(None)
        return

    parts = (message.text or "").split(maxsplit=1)
    code = parts[1].strip() if len(parts) > 1 else ""
    if not _is_test_auth_code(code):
        await message.reply(
            "❌ Неверный тестовый код.\n\n"
            "Формат: <code>/testauth XXXXXXXXXXXX</code>",
            parse_mode="HTML",
        )
        return

    tg_id = message.from_user.id
    now = sql.parse_to_moscow_naive(message.date)
    verified_at = now.strftime(“%Y-%m-%d %H:%M:%S”)
    sql.set_user_email_verified(tg_id, f”test_{tg_id}@almaly.kz”, verified_at)
    sql.delete_email_verification(tg_id)
    await state.set_state(None)

    await message.reply(
        "✅ Тестовая авторизация выполнена. Открываю главное меню.",
        parse_mode="HTML",
    )
    text, keyboard = main_menu(tg_id)
    await message.answer(text, reply_markup=keyboard, parse_mode="HTML")


@dp.message(Command("logout"))
async def logout_auth(message: Message, state: FSMContext):
    """
    Принудительный выход из авторизации (сброс email_verified).
    Полезно для настройки SMTP/повторной проверки почты.
    """
    tg_id = message.from_user.id
    user = sql.get_user_by_id(tg_id) or {}
    email = user.get("email") or "unknown@almaly.kz"

    sql.set_user_email_unverified(tg_id, email)
    sql.delete_email_verification(tg_id)
    await state.set_state(None)

    text, keyboard = auth_menu(tg_id)
    await message.reply("Вы вышли из авторизации. Открываю меню авторизации.", parse_mode="HTML")
    await message.answer(text, reply_markup=keyboard, parse_mode="HTML")


@dp.message(Command("help"))
async def handle_help_command(message: Message):
    text = (
        "<b>📖 Команды бота</b>\n\n"
        "/start — Открыть главное меню\n"
        "/cancel — Отменить текущее действие\n"
        "/logout — Выйти из авторизации (сбросить почту)\n\n"
        "<b>📚 База знаний</b> — инструкции и руководства\n"
        "<b>📤 Новая заявка</b> — подать обращение в IT\n"
        "<b>📥 Мои заявки</b> — отслеживать статус\n\n"
        "<i>По вопросам обращайтесь в IT-отдел через кнопку «📤 Новая заявка».</i>"
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("cancel"))
async def handle_cancel_command(message: Message, state: FSMContext):
    current = await state.get_state()
    await state.clear()
    if current is None:
        await message.reply("Нет активного действия для отмены.", parse_mode="HTML")
        return
    await message.reply("❌ Действие отменено.", parse_mode="HTML")
    text, keyboard = main_menu(message.from_user.id)
    await message.answer(text, reply_markup=keyboard, parse_mode="HTML")


@dp.callback_query(F.data == "cancel_fsm")
async def handle_cancel_callback(query: CallbackQuery, state: FSMContext):
    await state.clear()
    await query.answer("Действие отменено.")
    text, keyboard = main_menu(query.from_user.id)
    await query.message.answer(text, reply_markup=keyboard, parse_mode="HTML")


def main_menu(tg_id):
    if AUTH_ENABLED and not is_user_authorized(tg_id):
        return auth_menu(tg_id)
    open_ticket = sql.get_ticket_count(tg_id, "В работе")
    closed_ticket = sql.get_ticket_count(tg_id, "Завершена")
    user = sql.get_user_by_id(tg_id)
    organization = user.get("organization", "Нет данных")
    organization_phone = user.get("organization_phone", "Нет данных")

    text = (
        f"<b>🧑‍💻 Главное меню</b>\n\n"
        f"<b>📋 Компания:</b> {html.escape(organization)}\n"
        f"<b>☎️ Контактный номер:</b> {html.escape(organization_phone)}\n\n"
        f"<b>📬 Открытых заявок:</b> {open_ticket}\n"
        f"<b>📭 Закрытых заявок:</b> {closed_ticket}\n"
        f"\nВыберите интересующее действие ⬇️"
    )

    keyboard_buttons = [
        [InlineKeyboardButton(text="🏢 Моя компания", callback_data="my_company"),
         InlineKeyboardButton(text="📥 Мои заявки", callback_data="my_ticket")],
        [InlineKeyboardButton(text="📤 Новая заявка", callback_data="new_ticket"),
        InlineKeyboardButton(text="📚 База знаний", callback_data="faq_main")] # <--- И обязательно сюда
    ]

    if tg_id in config.ADMIN_USERS:
        keyboard_buttons.append([InlineKeyboardButton(text="⚙️ Панель администратора", callback_data="admin_panel")])

    keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)
    return text, keyboard


def new_ticket(tg_id):
    text = (
        f"<b>📤 Создание новой заявки</b>\n\n"
        f"Опишите вашу проблему как можно подробнее — это поможет решить её быстрее.\n\n"
        f"<b>Что стоит указать:</b>\n"
        f" - 🖥 Что происходит и на каком устройстве\n"
        f" - 🕐 Когда началось\n"
        f" - 📎 Можно приложить фото или файл\n\n"
        f"<b>Пример:</b> <i>Не печатает принтер на 4-м этаже, кабинет 412. Проблема с утра.</i>"
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="main_menu")]
    ])
    return text, keyboard


def my_ticket(tg_id):
    user = sql.get_user_by_id(tg_id)
    user_tickets_in_progress = sql.get_tickets_in_progress_by_user_id(tg_id)
    total_user_tickets_in_progress = len(user_tickets_in_progress)
    open_ticket = str(total_user_tickets_in_progress) if total_user_tickets_in_progress else "0"
    organization = user.get("organization", "Нет данных")
    organization_address = user.get("organization_adress", "Нет данных")

    if user_tickets_in_progress:
        text = (
            f"<b>📥 Мои заявки в работе</b>\n\n"
            f"<b>Компания:</b> {html.escape(organization)}\n"
            f"<b>Адрес заявки:</b> {html.escape(organization_address)}\n"
            f"<b>Заявок в работе:</b> {open_ticket}\n\n"
            f"Нажмите на заявку, чтобы открыть переписку:\n"
        )

        keyboard_rows = []
        for ticket in user_tickets_in_progress:
            ticket_id = ticket[0]
            ticket_caption = f"Заявка #{ticket_id} ({ticket[5]})"
            keyboard_rows.append([
                InlineKeyboardButton(
                    text=ticket_caption,
                    callback_data=f"user_ticket_{ticket_id}"
                )
            ])

        keyboard_rows.append(
            [InlineKeyboardButton(text="☑️ История заявок", callback_data="my_ticket_history")]
        )
        keyboard_rows.append(
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="main_menu")]
        )

        keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_rows)
    else:
        text = (
            '<b>📥 Мои заявки</b>\n\n'
            'У вас пока нет активных заявок. 📭\n'
            '- <i>Чтобы оставить заявку, воспользуйтесь меню </i><b>"📤 Новая заявка"</b>'
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="☑️ История заявок", callback_data="my_ticket_history")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="main_menu")]
        ])
    return text, keyboard


def my_ticket_history(tg_id, page=1, page_size=4):
    completed_tickets = sql.get_completed_tickets_by_user(tg_id)
    if completed_tickets:
        if len(completed_tickets) > page_size:
            start_index = (page - 1) * page_size
            end_index = start_index + page_size
            current_page_tickets = completed_tickets[start_index:end_index]
            text = f"<b>📨 История ваших завершенных заявок (страница {page}):</b>\n\n"
        else:
            current_page_tickets = completed_tickets
            text = "<b>📨 История ваших завершенных заявок:</b>\n\n"

        keyboard_buttons = []
        for ticket in current_page_tickets:
            ticket_id = ticket[0]
            rating_display = ""
            # Проверяем наличие оценки (поле rating может быть на позиции 8, если оно есть)
            if len(ticket) > 8 and ticket[8]:
                rating_display = f"\n<b>├ Оценка:</b> {ticket[8]}"
            
            text += (
                f"✅\n"
                f"<b>├ Номер заявки:</b> <code>#{ticket_id}</code>\n"
                f"<b>├ Время создания:</b> {ticket[5]}\n"
                f"<b>├ Сообщение:</b> - <em>{html.escape(ticket[4] or '')}</em>\n"
                f"<b>├ Комментарий исполнителя:</b> - <em>{html.escape(ticket[7] or '')}</em>{rating_display}\n"
                f"<b>└</b>\n\n"
            )
            # Добавляем кнопку для каждого тикета
            keyboard_buttons.append([
                InlineKeyboardButton(
                    text=f"🔄 Открыть заявку #{ticket_id} заново",
                    callback_data=f"reopen_{ticket_id}"
                )
            ])

        if len(completed_tickets) > page_size:
            nav_buttons = []
            if page > 1:
                nav_buttons.append(InlineKeyboardButton(text="🔙 Предыдущая", callback_data=f"my_ticket_page_{page - 1}"))
            if end_index < len(completed_tickets):
                nav_buttons.append(InlineKeyboardButton(text="🔜 Следующая", callback_data=f"my_ticket_page_{page + 1}"))
            if nav_buttons:
                keyboard_buttons.append(nav_buttons)

        keyboard_buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="my_ticket")])
        keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)
    else:
        text = "📭 У вас пока нет завершённых заявок."
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="my_ticket")]
        ])
    return text, keyboard


def user_ticket_controls(ticket_id: int):
    """
    Возвращает короткое сообщение и клавиатуру управления заявкой для пользователя.
    Используется, чтобы панель управления всегда была внизу переписки.
    """
    ticket_info = sql.get_ticket_info(ticket_id)
    status = ticket_info[6] if ticket_info else "Неизвестен"

    text = f"<b>🔧 Управление вашей заявкой</b> <code>#{ticket_id}</code>"

    keyboard_rows = []
    if status == "В работе":
        keyboard_rows.append(
            [InlineKeyboardButton(text="✏️ Написать сообщение", callback_data=f"user_reply_{ticket_id}")]
        )
    keyboard_rows.append(
        [InlineKeyboardButton(text="⬅️ Назад к заявкам", callback_data="my_ticket")]
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_rows)
    return text, keyboard


def admin_ticket_controls(ticket_id: int):
    """
    Возвращает короткое сообщение и клавиатуру управления заявкой для администратора.
    Используется, чтобы панель управления всегда была внизу переписки.
    """
    ticket_info = sql.get_ticket_info(ticket_id)
    status = ticket_info[6] if ticket_info else "Неизвестен"

    text = f"<b>🔧 Управление заявкой</b> <code>#{ticket_id}</code>"

    keyboard_rows = []
    if status == "В работе":
        keyboard_rows.append(
            [
                InlineKeyboardButton(text="✏️ Ответить", callback_data=f"admin_reply_{ticket_id}"),
                InlineKeyboardButton(text="✅ Завершить заявку", callback_data=f"complete_{ticket_id}")
            ]
        )
    keyboard_rows.append(
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_panel")]
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_rows)
    return text, keyboard


def my_company(tg_id):
    user = sql.get_user_by_id(tg_id)
    organization = user.get("organization", "Нет данных")
    organization_address = user.get("organization_adress", "Нет данных")
    organization_inn = user.get("organization_inn", "Нет данных")
    organization_phone = user.get("organization_phone", "Нет данных")

    text = (
        f"<b>🏢 Информация о компании</b>\n\n"
        f"<b>📋 Компания:</b> {html.escape(organization)}\n"
        f"<b>📍 Адрес:</b> {html.escape(organization_address)}\n"
        f"<b>📑 Почтовый адрес:</b> {html.escape(organization_inn)}\n"
        f"<b>☎️ Контактный номер:</b> <i>{html.escape(organization_phone)}</i>\n\n"
        f"<b>ЗАПОЛНИТЬ ДАННЫЕ О КОМПАНИИ ⬇️</b>"
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{'✅' if organization != 'Нет данных' else '❌'} Наименование компании", callback_data="edit_company_name")],
        [InlineKeyboardButton(text=f"{'✅' if organization_address != 'Нет данных' else '❌'} Фактический адрес", callback_data="edit_company_adress")],
        [InlineKeyboardButton(text=f"{'✅' if organization_inn != 'Нет данных' else '❌'} Почтовый адрес", callback_data="edit_company_inn")],
        [InlineKeyboardButton(text=f"{'✅' if organization_phone != 'Нет данных' else '❌'} Контактный номер", callback_data="edit_company_phone")],
        [InlineKeyboardButton(text="⬅️ В меню", callback_data="main_menu")]
    ])
    return text, keyboard


def edit_company_name(tg_id):
    text = f"📋 Введите наименование организации.\nПример: <code>ООО РОГА И КОПЫТА</code>"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="my_company")]
    ])
    return text, keyboard


def edit_company_address(tg_id):
    text = f"📍 Введите фактический адрес организации.\nПример: <code>г. Алматы, ул. Тимирязева, д. 18А</code>"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="my_company")]
    ])
    return text, keyboard


def edit_company_inn(tg_id):
    text = f"📑 Введите почтовый адрес компании.\nПример: <code>info@almaly.kz</code>"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="my_company")]
    ])
    return text, keyboard


def edit_company_phone(tg_id):
    text = f"☎️ Введите контактный номер телефона.\nПример: <code>+77771234567</code>"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="my_company")]
    ])
    return text, keyboard


def done_ticket(ticket_id: int):
    text = (
        f'🎉🥳 Успех, ваша заявка зарегистрирована!\n\n'
        f'<b>Номер заявки:</b> <code>#{ticket_id}</code>.\n\n'
        f'<i>PS: Отслеживайте статус ваших заявок в разделе</i> <b>"📥 Мои заявки"</b>'
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧑‍💻 Главное меню", callback_data="main_menu")]
    ])
    return text, keyboard


def admin_panel():
    total_open_tickets = sql.get_ticket_count(None, "В работе")
    total_closed_tickets = sql.get_ticket_count(None, "Завершена")
    all_tickets_in_progress = sql.get_all_tickets_in_progress()

    text = (
        f"<b>⚙️ Панель администратора</b>\n\n"
        f"<b>🔥 Заявок в работе:</b> {total_open_tickets}\n"
        f"<b>👍 Завершенных заявок:</b> {total_closed_tickets}\n\n"
        f"<b>⚠️ Внимание!</b> <i>Закрытые заявки не могут быть возвращены в работу. Будьте внимательны при завершении.</i>"
    )

    keyboard_buttons = []
    for ticket in all_tickets_in_progress:
        short_msg = (ticket[4][:40] + "…") if len(ticket[4]) > 40 else ticket[4]
        ticket_label = f"#{ticket[0]} — {short_msg}"
        keyboard_buttons.append([InlineKeyboardButton(text=ticket_label, callback_data=f"ticket_{ticket[0]}")])
    keyboard_buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="main_menu")])
    keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)
    return text, keyboard



def faq_main_menu(page: int = 1):
    # Увеличим количество пунктов на страницу, раз уж они теперь по два в ряд.
    # Например, 6 пунктов — это 3 ровных ряда.
    FAQ_PAGE_SIZE = 6 
    
    faq_items = list(FAQ_CONTENT.items())
    total = len(faq_items)
    
    text = f"<b>📚 База знаний (FAQ) - Страница {page}</b>\n\nЗдесь собраны ответы на самые частые вопросы. Выберите категорию:"
    keyboard_rows = []
    
    start_index = (page - 1) * FAQ_PAGE_SIZE
    end_index = start_index + FAQ_PAGE_SIZE
    page_items = faq_items[start_index:end_index]
    
    # --- Собираем кнопки категорий по две в ряд ---
    current_row = []
    for cat_key, cat_data in page_items:
        current_row.append(InlineKeyboardButton(text=cat_data["title"], callback_data=f"faq_cat_{cat_key}"))
        
        # Если в ряду собралось 2 кнопки, добавляем этот ряд в клавиатуру и очищаем его для следующих кнопок
        if len(current_row) == 2:
            keyboard_rows.append(current_row)
            current_row = []
            
    # Если осталась одна "нечетная" кнопка, добавляем её отдельным рядом
    if current_row:
        keyboard_rows.append(current_row)

    # --- Кнопки навигации (Вперед/Назад) ---
    # Они тоже будут на одной строке, так как мы добавляем их в один список nav_row
    nav_row = []
    if page > 1:
        nav_row.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"faq_page_{page-1}"))
    if end_index < total:
        nav_row.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"faq_page_{page+1}"))
        
    if nav_row:
        keyboard_rows.append(nav_row)
        
    # --- Кнопка "В главное меню" на всю ширину ---
    keyboard_rows.append([InlineKeyboardButton(text="🏠 В главное меню", callback_data="main_menu")])
    
    return text, InlineKeyboardMarkup(inline_keyboard=keyboard_rows)

def faq_category_menu(category_key):
    data = FAQ_CONTENT.get(category_key)
    if not data:
        return "Категория не найдена.", InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="faq_main")]])
    
    text = f"{data['title']}\n\n{data['text']}"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад в Базу знаний", callback_data="faq_main")],
        [InlineKeyboardButton(text="📤 Не помогло (Новая заявка)", callback_data="new_ticket")] # Крутая фича: сразу перевести в тикет
    ])
    return text, keyboard

@dp.callback_query(F.data.startswith('ticket_'))
async def handle_ticket_callback(query: CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    if user_id not in config.ADMIN_USERS:
        await query.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        ticket_id = int(query.data.split('_')[1])
    except (ValueError, IndexError):
        await query.answer("Некорректный запрос.", show_alert=True)
        return
    ticket_info = sql.get_ticket_info(ticket_id)
    messages = sql.get_ticket_messages(ticket_id)
    ticket_author = sql.get_user_by_id(ticket_info[1]) if ticket_info else None
    ticket_author_email = ticket_author.get("email") or "Нет данных" if ticket_author else "Нет данных"

    history_lines = []
    media_attachments = []
    for msg in messages:
        sender_role = msg[3]
        text_msg = msg[4]
        created_at = msg[5]
        msg_media_type = msg[6] if len(msg) > 6 else None
        msg_file_id = msg[7] if len(msg) > 7 else None
        prefix = "👤 Пользователь" if sender_role == "user" else "🛠 Админ"
        line = f"<b>{prefix}</b> ({created_at}):\n"
        if text_msg:
            line += f"<em>{html.escape(text_msg)}</em>\n"
        if msg_media_type:
            icon = "🖼" if msg_media_type == "photo" else "📎"
            line += f"{icon} <em>[вложение]</em>\n"
            media_attachments.append((msg_media_type, msg_file_id))
        history_lines.append(line)

    history_text = "\n".join(history_lines) if history_lines else "Переписка пока пуста."

    await state.set_state(None)

    text = (
        f"<b>Детали заявки:</b> <code>#{ticket_info[0]}</code>\n\n"
        f"<b>Пользователь ID:</b> <a href='tg://user?id={ticket_info[1]}'>{ticket_info[1]}</a>\n"
        f"<b>Организация:</b> {html.escape(ticket_info[2] or '')}\n"
        f"<b>Почта:</b> {html.escape(ticket_author_email)}\n"
        f"<b>Адрес:</b> {html.escape(ticket_info[3] or '')}\n\n"
        f"<b>Сообщение от пользователя:</b> - <em>{html.escape(ticket_info[4] or '')}</em>\n\n"
        f"<b>Время создания:</b> {ticket_info[5]}\n"
        f"<b>Статус:</b> {ticket_info[6]}\n\n"
        f"<b>Переписка:</b>\n{history_text}\n\n"
        f"<em>Вы можете ответить пользователю или завершить заявку.</em>"
    )

    await query.message.edit_text(text, parse_mode="HTML")

    ctrl_text, ctrl_keyboard = admin_ticket_controls(ticket_id)
    await query.message.answer(ctrl_text, reply_markup=ctrl_keyboard, parse_mode="HTML")

    # Отправляем вложения из переписки
    for att_media_type, att_file_id in media_attachments:
        await _send_media(query.message.chat.id, att_media_type, att_file_id)

    await query.answer()


@dp.callback_query(F.data.startswith('user_ticket_'))
async def handle_user_ticket_open(query: CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    try:
        ticket_id = int(query.data.split('_')[2])
    except (ValueError, IndexError):
        await query.answer("Некорректный запрос.", show_alert=True)
        return
    ticket_info = sql.get_ticket_info(ticket_id)

    if not ticket_info or ticket_info[1] != user_id:
        await query.answer("Заявка не найдена или вам недоступна.", show_alert=True)
        return

    messages = sql.get_ticket_messages(ticket_id)

    history_lines = []
    media_attachments = []
    for msg in messages:
        sender_role = msg[3]
        text_msg = msg[4]
        created_at = msg[5]
        msg_media_type = msg[6] if len(msg) > 6 else None
        msg_file_id = msg[7] if len(msg) > 7 else None
        prefix = "👤 Вы" if sender_role == "user" else "🛠 Поддержка"
        line = f"<b>{prefix}</b> ({created_at}):\n"
        if text_msg:
            line += f"<em>{html.escape(text_msg)}</em>\n"
        if msg_media_type:
            icon = "🖼" if msg_media_type == "photo" else "📎"
            line += f"{icon} <em>[вложение]</em>\n"
            media_attachments.append((msg_media_type, msg_file_id))
        history_lines.append(line)

    history_text = "\n".join(history_lines) if history_lines else "Переписка пока пуста."

    status = ticket_info[6]

    text = (
        f"<b>Заявка #{ticket_info[0]}</b>\n"
        f"<b>Статус:</b> {status}\n\n"
        f"<b>Описание:</b> {html.escape(ticket_info[4] or '')}\n\n"
        f"<b>Переписка:</b>\n{history_text}\n"
    )

    await query.message.edit_text(text, parse_mode="HTML")
    await query.answer()

    ctrl_text, ctrl_keyboard = user_ticket_controls(ticket_id)
    await query.message.answer(ctrl_text, reply_markup=ctrl_keyboard, parse_mode="HTML")

    # Отправляем вложения из переписки
    for att_media_type, att_file_id in media_attachments:
        await _send_media(query.message.chat.id, att_media_type, att_file_id)


@dp.callback_query(F.data.startswith('user_reply_'))
async def handle_user_reply_button(query: CallbackQuery, state: FSMContext):
    ticket_id = int(query.data.split('_')[2])
    ticket_info = sql.get_ticket_info(ticket_id)

    if not ticket_info or ticket_info[6] != "В работе":
        await query.answer("Заявка уже закрыта.", show_alert=True)
        return

    await state.set_state(UserStates.waiting_for_user_reply_to_ticket)
    await state.update_data(ticket_id=ticket_id)
    await query.answer()
    await query.message.answer(
        f"✏️ Напишите сообщение по заявке #{ticket_id}.\nМожно прикрепить фото или файл.",
        reply_markup=_cancel_keyboard(),
        parse_mode="HTML"
    )


@dp.message(UserStates.waiting_for_user_reply_to_ticket, F.content_type.in_({"text", "photo", "document"}))
async def handle_user_reply_message(message: Message, state: FSMContext):
    data = await state.get_data()
    ticket_id = data.get('ticket_id')
    user_id = message.from_user.id

    if not ticket_id:
        await message.reply("Ошибка: не найден номер заявки.")
        await state.set_state(None)
        return

    ticket_info = sql.get_ticket_info(ticket_id)
    if not ticket_info or ticket_info[1] != user_id:
        await message.reply("Заявка не найдена или вам недоступна.")
        await state.set_state(None)
        return

    if ticket_info[6] != "В работе":
        await message.reply("Заявка уже закрыта, сообщения к ней отправить нельзя.")
        await state.set_state(None)
        return

    media_type, file_id = _extract_media(message)
    text_msg = message.text or message.caption or ""
    created_at_dt = sql.parse_to_moscow_naive(message.date)
    created_at = created_at_dt.strftime("%Y-%m-%d %H:%M:%S")

    sql.add_ticket_message(ticket_id, user_id, "user", text_msg, created_at, media_type, file_id)

    notify_text = (
        f"💬 Новое сообщение по заявке #{ticket_id} от пользователя {user_id}:\n\n"
        f"<em>{html.escape(text_msg)}</em>"
    )
    notify_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📂 Открыть заявку #{ticket_id}", callback_data=f"ticket_{ticket_id}")]
    ])
    await _notify_admins(notify_text, notify_keyboard, media_type, file_id, f"📎 Вложение к заявке #{ticket_id}")

    await message.reply("Сообщение отправлено в поддержку.", parse_mode="HTML")
    # После отправки сообщения показываем мини‑панель управления внизу
    ctrl_text, ctrl_keyboard = user_ticket_controls(ticket_id)
    await message.answer(ctrl_text, reply_markup=ctrl_keyboard, parse_mode="HTML")
    await state.set_state(None)


@dp.message(UserStates.waiting_for_user_reply_to_ticket)
async def handle_user_reply_unsupported(message: Message, state: FSMContext):
    await message.reply("Поддерживаются только текст, фото и файлы. Пожалуйста, отправьте сообщение ещё раз.")


@dp.callback_query(F.data.startswith('admin_reply_'))
async def handle_admin_reply_button(query: CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    if user_id not in config.ADMIN_USERS:
        await query.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        ticket_id = int(query.data.split('_')[2])
    except (ValueError, IndexError):
        await query.answer("Некорректный запрос.", show_alert=True)
        return
    ticket_info = sql.get_ticket_info(ticket_id)

    if not ticket_info:
        await query.answer("Заявка не найдена.", show_alert=True)
        return

    if ticket_info[6] != "В работе":
        await query.answer("Заявка уже закрыта.", show_alert=True)
        return

    await state.set_state(UserStates.waiting_for_admin_reply_to_ticket)
    await state.update_data(ticket_id=ticket_id)
    await query.answer()
    await query.message.answer(
        f"✏️ Напишите ответ по заявке #{ticket_id}.\nМожно прикрепить фото или файл.",
        reply_markup=_cancel_keyboard(),
        parse_mode="HTML"
    )


@dp.message(UserStates.waiting_for_admin_reply_to_ticket, F.content_type.in_({"text", "photo", "document"}))
async def handle_admin_reply_message(message: Message, state: FSMContext):
    data = await state.get_data()
    ticket_id = data.get('ticket_id')
    admin_id = message.from_user.id

    if admin_id not in config.ADMIN_USERS:
        await state.clear()
        return

    if not ticket_id:
        await message.reply("Ошибка: не найден номер заявки.")
        await state.set_state(None)
        return

    ticket_info = sql.get_ticket_info(ticket_id)
    if not ticket_info:
        await message.reply("Заявка не найдена.")
        await state.set_state(None)
        return

    if ticket_info[6] != "В работе":
        await message.reply("Заявка уже закрыта, переписка завершена.")
        await state.set_state(None)
        return

    media_type, file_id = _extract_media(message)
    text_msg = message.text or message.caption or ""
    created_at_dt = sql.parse_to_moscow_naive(message.date)
    created_at = created_at_dt.strftime("%Y-%m-%d %H:%M:%S")

    sql.add_ticket_message(ticket_id, admin_id, "admin", text_msg, created_at, media_type, file_id)

    user_id = ticket_info[1]
    reply_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📂 Открыть заявку #{ticket_id}", callback_data=f"user_ticket_{ticket_id}")]
    ])
    await bot.send_message(
        user_id,
        f"🛠 Ответ по вашей заявке #{ticket_id}:\n\n<em>{html.escape(text_msg)}</em>",
        reply_markup=reply_keyboard,
        parse_mode="HTML"
    )
    if media_type and file_id:
        await _send_media(user_id, media_type, file_id, caption="📎 Вложение от поддержки")

    await message.reply("Сообщение отправлено пользователю.", parse_mode="HTML")
    # После ответа пользователю добавляем мини‑панель управления внизу
    ctrl_text, ctrl_keyboard = admin_ticket_controls(ticket_id)
    await message.answer(ctrl_text, reply_markup=ctrl_keyboard, parse_mode="HTML")
    await state.set_state(None)


@dp.message(UserStates.waiting_for_admin_reply_to_ticket)
async def handle_admin_reply_unsupported(message: Message, state: FSMContext):
    await message.reply("Поддерживаются только текст, фото и файлы. Пожалуйста, отправьте сообщение ещё раз.")


@dp.callback_query(F.data.startswith('my_ticket_page_'))
async def handle_ticket_page_callback(query: CallbackQuery):
    page = int(query.data.split('_')[3])
    await query.answer()
    text, keyboard = my_ticket_history(query.from_user.id, page)
    await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


@dp.callback_query(F.data.startswith('reopen_'))
async def handle_reopen_ticket(query: CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    ticket_id = int(query.data.split('_')[1])
    ticket_info = sql.get_ticket_info(ticket_id)

    if not ticket_info:
        await query.answer("Заявка не найдена.", show_alert=True)
        return

    # Проверяем, что тикет принадлежит пользователю
    if ticket_info[1] != user_id:
        await query.answer("Эта заявка вам недоступна.", show_alert=True)
        return

    # Проверяем, что тикет закрыт
    if ticket_info[6] != "Завершена":
        await query.answer("Заявка уже открыта.", show_alert=True)
        return

    # Переводим пользователя в состояние ожидания причины повторного открытия
    await state.set_state(UserStates.waiting_for_reopen_reason)
    await state.update_data(ticket_id=ticket_id)
    await query.answer()
    await query.message.answer(
        f"🔄 Вы хотите открыть заявку <code>#{ticket_id}</code> заново.\n\n"
        f"<b>Пожалуйста, опишите причину повторного открытия:</b>\n"
        f"<i>(Например: проблема не решена, появилась новая проблема, требуется доработка и т.д.)</i>",
        reply_markup=_cancel_keyboard(),
        parse_mode="HTML"
    )


@dp.callback_query(F.data.startswith('rate_'))
async def handle_ticket_rating(query: CallbackQuery):
    user_id = query.from_user.id
    parts = query.data.split('_')
    try:
        ticket_id = int(parts[1])
    except (ValueError, IndexError):
        await query.answer("Некорректный запрос.", show_alert=True)
        return
    rating_value = parts[2] if len(parts) > 2 else ""
    
    ticket_info = sql.get_ticket_info(ticket_id)
    if not ticket_info:
        await query.answer("Заявка не найдена.", show_alert=True)
        return
    
    # Проверяем, что тикет принадлежит пользователю
    if ticket_info[1] != user_id:
        await query.answer("Эта заявка вам недоступна.", show_alert=True)
        return
    
    # Проверяем, что тикет закрыт
    if ticket_info[6] != "Завершена":
        await query.answer("Можно оценить только завершенные заявки.", show_alert=True)
        return
    
    # Сохраняем оценку
    rating_text = {
        'poor': 'Не удовлетворен(а)',
        'satisfied': 'Удовлетворен(а)',
        'excellent': 'Отлично'
    }
    
    if rating_value not in rating_text:
        await query.answer("Некорректная оценка.", show_alert=True)
        return
    rating_display = rating_text[rating_value]
    sql.update_ticket_rating(ticket_id, rating_display)

    # Отправляем уведомление администраторам об оценке
    user_info = sql.get_user_by_id(user_id)
    user_display = f"@{user_info.get('user_name')}" if user_info and user_info.get('user_name') else f"ID: {user_id}"

    admin_rating_text = (
        f"‼️‼️ <b>НОВАЯ ОЦЕНКА ЗАЯВКИ</b>\n\n"
        f"👤 <b>Пользователь:</b> {user_display}\n"
        f"📋 <b>Заявка №:</b> <code>#{ticket_id}</code>\n"
        f"⭐ <b>Оценка:</b> {rating_display}\n"
        f"📝 <b>Тема заявки:</b> {html.escape(ticket_info[4] or '')}\n"
        f"🏢 <b>Компания:</b> {html.escape(ticket_info[2] or '')}"
    )

    admin_rating_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚙️ Панель администратора", callback_data="admin_panel")]
    ])

    await _notify_admins(admin_rating_text, admin_rating_keyboard)

    await query.answer(f"✅ Спасибо за оценку: {rating_display}!")
    
    # Получаем информацию о тикете для обновления сообщения
    ticket_info = sql.get_ticket_info(ticket_id)
    current_time = sql.parse_to_moscow_naive(None)
    time_ticket = sql.parse_to_moscow_naive(ticket_info[5])
    time_difference = current_time - time_ticket
    duration = _format_duration(time_difference.total_seconds())

    # Получаем комментарий исполнителя
    completion_comment = ticket_info[7] if ticket_info[7] else "Комментарий отсутствует"

    # Обновляем сообщение, убирая кнопки оценки и показывая оценку
    completion_message = (
        f"🎉 Ваша заявка <code>#{ticket_id}</code> выполнена!\n"
        f"<b>Время выполнения:</b> {duration}.\n\n"
        f"<b>Ответ исполнителя:</b> - <em>{html.escape(completion_comment or '')}</em>\n\n"
        f"<b>⭐ Ваша оценка:</b> {rating_display}"
    )

    keyboard_after_rating = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Открыть заявку заново", callback_data=f"reopen_{ticket_id}")],
        [InlineKeyboardButton(text="☑️ История заявок", callback_data="my_ticket_history"),
         InlineKeyboardButton(text="🧑‍💻 Главное меню", callback_data="main_menu")]
    ])
    
    await query.message.edit_text(completion_message, reply_markup=keyboard_after_rating, parse_mode="HTML")


@dp.callback_query(F.data.startswith('company_page:'))
async def handle_company_page(query: CallbackQuery):
    """
    Обработка листания страниц списка компаний: company_page:1, company_page:2, ...
    """
    await query.answer()
    try:
        page = int(query.data.split(':')[1])
    except (ValueError, IndexError):
        await query.answer("Некорректный запрос.", show_alert=True)
        return
    text, keyboard = get_company_keyboard(page=page)
    await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


@dp.callback_query(F.data.startswith('company_select:'))
async def handle_company_select(query: CallbackQuery, state: FSMContext):
    """
    Обработка нажатия на конкретную компанию: company_select:company_1
    """
    await query.answer()
    user_id = query.from_user.id
    company_name = query.data.split(':', 1)[1]  # всё, что после "company_select:"

    allowed_companies = sql.get_all_companies()
    if company_name not in allowed_companies:
        await query.answer("Некорректный выбор.", show_alert=True)
        return

    # Сохраняем выбранную компанию в БД (поле 'organization')
    sql.update_user_field(user_id, 'organization', company_name)

    # Показываем обновлённую информацию "Моя компания"
    text, keyboard = my_company(user_id)
    await query.message.edit_text(
        f"✅ Компания установлена: <b>{company_name}</b>\n\n" + text,
        reply_markup=keyboard,
        parse_mode="HTML"
    )
    await state.set_state(None)


# --- Авторизация ---

@dp.callback_query(F.data == "auth_menu")
async def handle_auth_menu(query: CallbackQuery, state: FSMContext):
    if not AUTH_ENABLED:
        await query.answer("Авторизация отключена.", show_alert=True)
        return
    await state.set_state(None)
    await query.answer()
    text, keyboard = auth_menu(query.from_user.id)
    await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


@dp.callback_query(F.data == "auth_set_email")
async def handle_auth_set_email(query: CallbackQuery, state: FSMContext):
    if not AUTH_ENABLED:
        await query.answer("Авторизация отключена.", show_alert=True)
        return
    await query.answer()
    await state.set_state(UserStates.waiting_for_email)
    await query.message.answer(
        "📧 Введите вашу корпоративную почту.\n"
        "Например: <code>name@almaly.kz</code>",
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "auth_enter_code")
async def handle_auth_enter_code(query: CallbackQuery, state: FSMContext):
    if not AUTH_ENABLED:
        await query.answer("Авторизация отключена.", show_alert=True)
        return
    await query.answer()
    await state.set_state(UserStates.waiting_for_email_code)
    await query.message.answer(
        "🔐 Введите код подтверждения из письма.\n"
        "Код состоит из 6 цифр.",
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "auth_resend_code")
async def handle_auth_resend_code(query: CallbackQuery, state: FSMContext):
    if not AUTH_ENABLED:
        await query.answer("Авторизация отключена.", show_alert=True)
        return
    user_id = query.from_user.id
    await query.answer()
    user = sql.get_user_by_id(user_id) or {}
    email = user.get("email")
    if not email:
        await query.message.answer("Сначала укажите почту кнопкой «📧 Указать почту».", parse_mode="HTML")
        return
    if not _is_email_allowed(email):
        await query.message.answer(
            "У вас указана почта с недопустимым доменом. Укажите корректную корпоративную почту.",
            parse_mode="HTML",
        )
        await state.set_state(UserStates.waiting_for_email)
        return
    # Rate limit: не чаще одного раза в 60 секунд
    verification = sql.get_email_verification(user_id)
    if verification:
        last_sent = sql.parse_to_moscow_naive(verification["created_at"])
        now = sql.parse_to_moscow_naive(None)
        elapsed = (now - last_sent).total_seconds()
        if elapsed < 60:
            remaining = int(60 - elapsed)
            await query.message.answer(
                f"⏳ Подождите <b>{remaining} сек.</b> перед повторной отправкой.",
                parse_mode="HTML",
            )
            return
    try:
        await issue_email_code(user_id, email)
    except Exception as e:
        logging.error("SMTP error for tg_id=%s: %s", user_id, e)
        await query.message.answer("Не удалось отправить письмо. Обратитесь к администратору.", parse_mode="HTML")
        return
    await query.message.answer(
        f"✅ Код отправлен повторно на <code>{email}</code>.\n"
        "Теперь введите код в боте.",
        parse_mode="HTML",
    )
    await state.set_state(UserStates.waiting_for_email_code)


# --- Главное меню ---

@dp.callback_query(F.data == "main_menu")
async def handle_main_menu(query: CallbackQuery, state: FSMContext):
    await state.set_state(None)
    await query.answer()
    text, keyboard = main_menu(query.from_user.id)
    if query.message.document or query.message.photo:
        await query.message.delete()
        await query.message.answer(text, reply_markup=keyboard, parse_mode="HTML")
    else:
        await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


# --- Панель администратора ---

@dp.callback_query(F.data == "admin_panel")
async def handle_admin_panel(query: CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    if user_id not in config.ADMIN_USERS:
        await query.answer("Доступ запрещён.", show_alert=True)
        return
    await state.set_state(None)
    await query.answer()
    text, keyboard = admin_panel()
    await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


# --- FAQ ---

@dp.callback_query(F.data == "faq_main")
async def handle_faq_main(query: CallbackQuery, state: FSMContext):
    await state.set_state(None)
    try:
        await query.answer()
    except Exception as e:
        logging.warning("query.answer failed (faq_main): %s", e)
    text, keyboard = faq_main_menu(page=1)
    try:
        if query.message.document or query.message.photo:
            await query.message.delete()
            await query.message.answer(text, reply_markup=keyboard, parse_mode="HTML")
        else:
            await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
    except Exception as e:
        logging.warning("edit_text failed (faq_main): %s", e)


@dp.callback_query(F.data.startswith("faq_page_"))
async def handle_faq_page(query: CallbackQuery, state: FSMContext):
    try:
        page = int(query.data.split('_')[2])
    except (ValueError, IndexError):
        await query.answer("Некорректный запрос.", show_alert=True)
        return
    await state.set_state(None)
    await query.answer()
    text, keyboard = faq_main_menu(page=page)
    if query.message.document or query.message.photo:
        await query.message.delete()
        await query.message.answer(text, reply_markup=keyboard, parse_mode="HTML")
    else:
        await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


@dp.callback_query(F.data.startswith("faq_cat_"))
async def handle_faq_cat(query: CallbackQuery, state: FSMContext):
    category_key = query.data[len("faq_cat_"):]
    await state.set_state(None)
    try:
        await query.answer()
    except Exception as e:
        logging.warning("query.answer failed (faq_cat): %s", e)
    data = FAQ_CONTENT.get(category_key)
    text, keyboard = faq_category_menu(category_key)
    if data and "file_path" in data and os.path.exists(data["file_path"]):
        file = FSInputFile(data["file_path"])
        try:
            await query.message.delete()
        except Exception as e:
            logging.warning("message.delete failed (faq_cat): %s", e)
        await query.message.answer_document(
            document=file,
            caption=text,
            reply_markup=keyboard,
            parse_mode="HTML"
        )
    else:
        try:
            await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
        except Exception as e:
            logging.warning("edit_text failed (faq_cat): %s", e)


# --- Завершение заявки (администратор) ---

@dp.callback_query(F.data.startswith("complete_"))
async def handle_complete_ticket(query: CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    if user_id not in config.ADMIN_USERS:
        await query.answer("Доступ запрещён.", show_alert=True)
        return
    ticket_id = int(query.data.split('_')[1])
    ticket_info = sql.get_ticket_info(ticket_id)
    if not ticket_info:
        await query.answer("Заявка не найдена.", show_alert=True)
        return
    if ticket_info[6] != "В работе":
        await query.answer("Заявка уже закрыта.", show_alert=True)
        return
    await state.set_state(UserStates.waiting_for_completion_comment)
    await state.update_data(ticket_id=ticket_id)
    await query.answer()
    await query.message.answer(
        f"✏️ Пожалуйста, напишите заключение по заявке <code>#{ticket_id}</code>.\n\n"
        f"<i>Опишите, что было выполнено и как решена проблема. Это заключение будет отправлено пользователю.</i>",
        reply_markup=_cancel_keyboard(),
        parse_mode="HTML"
    )


# --- Профиль компании ---

@dp.callback_query(F.data == "my_company")
async def handle_my_company(query: CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    if AUTH_ENABLED and not is_user_authorized(user_id):
        await state.set_state(None)
        await query.answer("Сначала подтвердите почту.", show_alert=True)
        text, keyboard = auth_menu(user_id)
        await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
        return
    await state.set_state(None)
    await query.answer()
    text, keyboard = my_company(user_id)
    await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


@dp.callback_query(F.data == "edit_company_name")
async def handle_edit_company_name(query: CallbackQuery, state: FSMContext):
    await state.set_state(None)
    await query.answer()
    text, keyboard = get_company_keyboard(page=1)
    await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


@dp.callback_query(F.data == "edit_company_adress")
async def handle_edit_company_adress(query: CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    await state.set_state(UserStates.waiting_for_company_address)
    await query.answer()
    text, keyboard = edit_company_address(user_id)
    await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


@dp.callback_query(F.data == "edit_company_inn")
async def handle_edit_company_inn(query: CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    await state.set_state(UserStates.waiting_for_company_inn)
    await query.answer()
    text, keyboard = edit_company_inn(user_id)
    await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


@dp.callback_query(F.data == "edit_company_phone")
async def handle_edit_company_phone(query: CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    await state.set_state(UserStates.waiting_for_company_phone)
    await query.answer()
    text, keyboard = edit_company_phone(user_id)
    await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


# --- Новая заявка / Мои заявки ---

@dp.callback_query(F.data == "new_ticket")
async def handle_new_ticket(query: CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    if AUTH_ENABLED and not is_user_authorized(user_id):
        await query.answer("Сначала подтвердите почту.", show_alert=True)
        text, keyboard = auth_menu(user_id)
        await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
        return
    await state.set_state(UserStates.waiting_for_ticket_message)
    await query.answer()
    text, keyboard = new_ticket(user_id)
    if query.message.document or query.message.photo:
        await query.message.delete()
        await query.message.answer(text, reply_markup=keyboard, parse_mode="HTML")
    else:
        await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


@dp.callback_query(F.data == "my_ticket")
async def handle_my_ticket(query: CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    if AUTH_ENABLED and not is_user_authorized(user_id):
        await state.set_state(None)
        await query.answer("Сначала подтвердите почту.", show_alert=True)
        text, keyboard = auth_menu(user_id)
        await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
        return
    await state.set_state(None)
    await query.answer()
    text, keyboard = my_ticket(user_id)
    await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


@dp.callback_query(F.data == "my_ticket_history")
async def handle_my_ticket_history(query: CallbackQuery, state: FSMContext):
    user_id = query.from_user.id
    if AUTH_ENABLED and not is_user_authorized(user_id):
        await state.set_state(None)
        await query.answer("Сначала подтвердите почту.", show_alert=True)
        text, keyboard = auth_menu(user_id)
        await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
        return
    await state.set_state(None)
    await query.answer()
    text, keyboard = my_ticket_history(user_id)
    await query.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")


@dp.message(UserStates.waiting_for_email)
async def handle_email_input(message: Message, state: FSMContext):
    if not AUTH_ENABLED:
        await message.reply("Авторизация отключена.", parse_mode="HTML")
        await state.set_state(None)
        return
    tg_id = message.from_user.id
    email = _normalize_email(message.text or "")
    if not _is_email_allowed(email):
        allowed = ", ".join(sorted(ALLOWED_EMAIL_DOMAINS))
        await message.reply(
            "❌ Почта некорректна или домен не разрешён.\n\n"
            f"<b>Разрешённые домены:</b>\n<code>{allowed}</code>\n\n"
            "Попробуйте ещё раз.",
            parse_mode="HTML",
        )
        return

    # Сохраняем почту как неподтверждённую
    sql.set_user_email_unverified(tg_id, email)
    try:
        await issue_email_code(tg_id, email)
    except Exception as e:
        logging.error("SMTP error for tg_id=%s: %s", tg_id, e)
        await message.reply("Не удалось отправить письмо. Обратитесь к администратору.", parse_mode="HTML")
        return

    await message.reply(
        f"✅ Код отправлен на <code>{email}</code>.\n"
        "Введите код в боте.",
        parse_mode="HTML",
    )
    await state.set_state(UserStates.waiting_for_email_code)


@dp.message(UserStates.waiting_for_email_code)
async def handle_email_code_input(message: Message, state: FSMContext):
    if not AUTH_ENABLED:
        await message.reply("Авторизация отключена.", parse_mode="HTML")
        await state.set_state(None)
        return
    tg_id = message.from_user.id
    code_raw = (message.text or "").strip()

    # Тестовый обход авторизации (12-символьный код)
    if _is_test_auth_code(code_raw):
        now = sql.parse_to_moscow_naive(message.date)
        verified_at = now.strftime("%Y-%m-%d %H:%M:%S")
        sql.set_user_email_verified(tg_id, f"test_{tg_id}@test.local", verified_at)
        sql.delete_email_verification(tg_id)
        await state.set_state(None)
        await message.reply(
            "✅ Тестовая авторизация выполнена. Открываю главное меню.",
            parse_mode="HTML",
        )
        text, keyboard = main_menu(tg_id)
        await message.answer(text, reply_markup=keyboard, parse_mode="HTML")
        return

    if not re.fullmatch(r"\d{6}", code_raw):
        await message.reply("Введите код из 6 цифр.", parse_mode="HTML")
        return

    verification = sql.get_email_verification(tg_id)
    user = sql.get_user_by_id(tg_id) or {}
    email = (verification or {}).get("email") or user.get("email")

    if not verification or not email:
        await message.reply(
            "Код не найден. Нажмите «📧 Указать почту» и получите новый код.",
            parse_mode="HTML",
        )
        await state.set_state(None)
        return

    # Проверка TTL
    now = sql.parse_to_moscow_naive(None)
    expires_at = sql.parse_to_moscow_naive(verification["expires_at"])
    if now > expires_at:
        await message.reply(
            "⌛ Код истёк. Нажмите «🔁 Отправить код ещё раз».",
            parse_mode="HTML",
        )
        await state.set_state(None)
        return

    # Проверка попыток
    attempts = int(verification.get("attempts") or 0)
    if attempts >= EMAIL_CODE_MAX_ATTEMPTS:
        await message.reply(
            "🚫 Превышено количество попыток. Нажмите «🔁 Отправить код ещё раз».",
            parse_mode="HTML",
        )
        await state.set_state(None)
        return

    salt = os.getenv("EMAIL_CODE_SALT", "")
    expected = verification["code_hash"]
    got = sql.hash_verification_code(code_raw, salt)

    if got != expected:
        sql.increment_email_verification_attempts(tg_id)
        left = EMAIL_CODE_MAX_ATTEMPTS - (attempts + 1)
        await message.reply(
            f"❌ Неверный код. Осталось попыток: <b>{left}</b>.",
            parse_mode="HTML",
        )
        return

    verified_at = now.strftime("%Y-%m-%d %H:%M:%S")
    sql.set_user_email_verified(tg_id, email, verified_at)
    sql.delete_email_verification(tg_id)
    await state.set_state(None)

    await message.reply(
        f"✅ Почта подтверждена: <code>{email}</code>\n\n"
        "Добро пожаловать! Открываю главное меню.",
        parse_mode="HTML",
    )
    text, keyboard = main_menu(tg_id)
    await message.answer(text, reply_markup=keyboard, parse_mode="HTML")


@dp.message(UserStates.waiting_for_company_address)
async def handle_company_address(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if not value:
        await message.reply("Адрес не может быть пустым. Введите адрес ещё раз.")
        return
    if len(value) > 200:
        await message.reply("Адрес слишком длинный (максимум 200 символов). Введите адрес ещё раз.")
        return
    sql.update_user_field(message.from_user.id, 'organization_adress', value)
    text, keyboard = my_company(message.from_user.id)
    await message.reply(text, reply_markup=keyboard, parse_mode="HTML")
    await state.set_state(None)


@dp.message(UserStates.waiting_for_company_inn)
async def handle_company_inn(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if not value:
        await message.reply("Почтовый адрес не может быть пустым. Введите адрес ещё раз.")
        return
    if len(value) > 100:
        await message.reply("Адрес слишком длинный (максимум 100 символов). Введите адрес ещё раз.")
        return
    sql.update_user_field(message.from_user.id, 'organization_inn', value)
    text, keyboard = my_company(message.from_user.id)
    await message.reply(text, reply_markup=keyboard, parse_mode="HTML")
    await state.set_state(None)


@dp.message(UserStates.waiting_for_company_phone)
async def handle_company_phone(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if not value:
        await message.reply("Телефон не может быть пустым. Введите номер ещё раз.")
        return
    if len(value) > 30:
        await message.reply("Номер телефона слишком длинный (максимум 30 символов). Введите номер ещё раз.")
        return
    sql.update_user_field(message.from_user.id, 'organization_phone', value)
    text, keyboard = my_company(message.from_user.id)
    await message.reply(text, reply_markup=keyboard, parse_mode="HTML")
    await state.set_state(None)


@dp.message(UserStates.waiting_for_ticket_message, F.content_type.in_({"text", "photo", "document"}))
async def handle_ticket_message(message: Message, state: FSMContext):
    user_id = message.from_user.id
    username = message.from_user.username
    user = sql.get_user_by_id(user_id)
    organization = user.get("organization", "Нет данных")
    addres_ticket = user.get("organization_adress", "Нет данных")
    organization_phone = user.get("organization_phone", "Нет данных")
    media_type, file_id = _extract_media(message)
    message_ticket = message.text or message.caption or ""

    if not message_ticket.strip():
        await message.reply(
            "⚠️ Пожалуйста, добавьте описание к заявке.\n\n"
            "Если прикладываете фото или файл — напишите подпись к нему, что именно произошло.",
            parse_mode="HTML",
        )
        return

    last_ticket_time_str = user.get("data_ticket")
    if last_ticket_time_str:
        last_ticket_dt = sql.parse_to_moscow_naive(last_ticket_time_str)
        now_dt = sql.parse_to_moscow_naive(None)
        elapsed = (now_dt - last_ticket_dt).total_seconds()
        if elapsed < 30:
            remaining = int(30 - elapsed)
            await message.reply(f"⏳ Подождите {remaining} сек. перед подачей следующей заявки.")
            return

    time_ticket_dt = sql.parse_to_moscow_naive(message.date)
    time_ticket = time_ticket_dt.strftime("%Y-%m-%d %H:%M:%S")
    state_ticket = "В работе"
    ticket_comm = ""

    last_ticket_number = sql.add_ticket(user_id, organization, addres_ticket, message_ticket, time_ticket, state_ticket, ticket_comm)

    if last_ticket_number:
        # Если есть вложение — сохраняем его в переписку сразу
        if media_type and file_id:
            sql.add_ticket_message(last_ticket_number, user_id, "user", message_ticket, time_ticket, media_type, file_id)

        sql.update_user_field(user_id, 'history_ticket', str(last_ticket_number))
        sql.update_user_field(user_id, 'data_ticket', time_ticket)
        sql.update_user_field(user_id, 'user_name', username)

        text, keyboard = done_ticket(last_ticket_number)
        await message.reply(text, reply_markup=keyboard, parse_mode="HTML")

        user_display = f"@{username}" if username else f"ID: {user_id}"
        admin_text = (
            f"📬❗️\nПользователь {html.escape(user_display)} создал новую заявку с номером <code>#{last_ticket_number}</code>.\n\n"
            f"<b>Сообщение от пользователя:</b>\n - <em>{html.escape(message_ticket)}</em>\n\n"
            f"<b>Телефон:</b> {html.escape(organization_phone or '')}\n"
            f"<b>Компания:</b> {html.escape(organization or '')}\n"
            f"<b>Адрес:</b> {html.escape(addres_ticket or '')}\n"
        )
        keyboard_markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"📂 Открыть заявку #{last_ticket_number}", callback_data=f"ticket_{last_ticket_number}")],
            [InlineKeyboardButton(text="⚙️ Панель администратора", callback_data="admin_panel")]
        ])
        await _notify_admins(admin_text, keyboard_markup, media_type, file_id, f"📎 Вложение к заявке #{last_ticket_number}")
    else:
        await message.reply("Ошибка при получении заявки.")
    await state.set_state(None)


@dp.message(UserStates.waiting_for_ticket_message)
async def handle_ticket_message_unsupported(message: Message, state: FSMContext):
    await message.reply("Поддерживаются только текст, фото и файлы. Пожалуйста, опишите проблему ещё раз.")


@dp.message(UserStates.waiting_for_completion_comment)
async def handle_completion_comment(message: Message, state: FSMContext):
    admin_id = message.from_user.id
    if admin_id not in config.ADMIN_USERS:
        await state.clear()
        return
    data = await state.get_data()
    ticket_id = data.get('ticket_id')

    if not ticket_id:
        await message.reply("Ошибка: не найден номер заявки.")
        await state.set_state(None)
        return

    ticket_info = sql.get_ticket_info(ticket_id)
    if not ticket_info:
        await message.reply("Заявка не найдена.")
        await state.set_state(None)
        return

    if ticket_info[6] != "В работе":
        await message.reply("Заявка уже закрыта.")
        await state.set_state(None)
        return

    # Сохраняем заключение и закрываем задачу
    completion_comment = (message.text or "").strip()
    if not completion_comment:
        await message.reply("⚠️ Заключение не может быть пустым. Напишите, что было выполнено.")
        return
    sql.update_ticket_comment(ticket_id, completion_comment)
    sql.update_ticket_status(ticket_id, "Завершена")

    # Вычисляем время выполнения
    current_time = sql.parse_to_moscow_naive(None)
    time_ticket = sql.parse_to_moscow_naive(ticket_info[5])
    time_difference = current_time - time_ticket
    duration = _format_duration(time_difference.total_seconds())

    user_id = ticket_info[1]
    completion_message = (
        f"🎉 Ваша заявка <code>#{ticket_id}</code> выполнена!\n"
        f"<b>Время выполнения:</b> {duration}.\n\n"
        f"<b>Ответ исполнителя:</b> - <em>{html.escape(completion_comment or '')}</em>\n\n"
        f"<b>📊 Пожалуйста, оцените качество выполнения заявки:</b>\n"
        f"<em>Ваша оценка поможет нам улучшить сервис!</em>"
    )

    keyboard_markup_user = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Открыть заявку заново", callback_data=f"reopen_{ticket_id}")],
        [
            InlineKeyboardButton(text="❌ Не удовлетворен(а)", callback_data=f"rate_{ticket_id}_poor"),
            InlineKeyboardButton(text="✅ Удовлетворен(а)", callback_data=f"rate_{ticket_id}_satisfied")
        ],
        [InlineKeyboardButton(text="⭐ Отлично", callback_data=f"rate_{ticket_id}_excellent")]
    ])

    keyboard_markup_admin = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚙️ Панель администратора", callback_data="admin_panel")]
    ])

    await bot.send_message(user_id, completion_message, reply_markup=keyboard_markup_user, parse_mode="HTML")
    await message.reply("✅ Заявка успешно завершена!", reply_markup=keyboard_markup_admin, parse_mode="HTML")
    await state.set_state(None)


@dp.message(UserStates.waiting_for_reopen_reason)
async def handle_reopen_reason(message: Message, state: FSMContext):
    user_id = message.from_user.id
    data = await state.get_data()
    ticket_id = data.get('ticket_id')

    if not ticket_id:
        await message.reply("Ошибка: не найден номер заявки.")
        await state.set_state(None)
        return

    ticket_info = sql.get_ticket_info(ticket_id)
    if not ticket_info:
        await message.reply("Заявка не найдена.")
        await state.set_state(None)
        return

    # Проверяем, что тикет принадлежит пользователю
    if ticket_info[1] != user_id:
        await message.reply("Эта заявка вам недоступна.")
        await state.set_state(None)
        return

    # Проверяем, что тикет закрыт
    if ticket_info[6] != "Завершена":
        await message.reply("Заявка уже открыта.")
        await state.set_state(None)
        return

    # Сохраняем причину повторного открытия
    reopen_reason = (message.text or "").strip()
    if not reopen_reason:
        await message.reply("⚠️ Причина не может быть пустой. Опишите, почему открываете заявку заново.")
        return

    # Обновляем статус тикета обратно на "В работе"
    sql.update_ticket_status(ticket_id, "В работе")
    
    # Добавляем сообщение в переписку о повторном открытии
    created_at_dt = sql.parse_to_moscow_naive(message.date)
    created_at = created_at_dt.strftime("%Y-%m-%d %H:%M:%S")
    reopen_message = f"🔄 Заявка открыта заново пользователем.\n<b>Причина:</b> {reopen_reason}"
    sql.add_ticket_message(ticket_id, user_id, "user", reopen_message, created_at)

    # Уведомляем пользователя
    success_message = (
        f"✅ Заявка <code>#{ticket_id}</code> успешно открыта заново!\n\n"
        f"<b>Ваше сообщение:</b> <em>{html.escape(reopen_reason)}</em>\n\n"
        f"<i>Заявка возвращена в работу, администратор будет уведомлен.</i>"
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📥 Мои заявки", callback_data="my_ticket"),
         InlineKeyboardButton(text="🧑‍💻 Главное меню", callback_data="main_menu")]
    ])
    await message.reply(success_message, reply_markup=keyboard, parse_mode="HTML")

    # Уведомляем администратора
    ticket_info = sql.get_ticket_info(ticket_id)
    admin_notification = (
        f"🔄 <b>Заявка открыта заново!</b>\n\n"
        f"<b>Номер заявки:</b> <code>#{ticket_id}</code>\n"
        f"<b>Пользователь ID:</b> <a href='tg://user?id={user_id}'>{user_id}</a>\n"
        f"<b>Организация:</b> {html.escape(ticket_info[2] or '')}\n"
        f"<b>Адрес:</b> {html.escape(ticket_info[3] or '')}\n\n"
        f"<b>Причина повторного открытия:</b>\n<em>{html.escape(reopen_reason or '')}</em>"
    )
    keyboard_admin = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚙️ Панель администратора", callback_data="admin_panel")]
    ])
    await _notify_admins(admin_notification, keyboard_admin)
    
    await state.set_state(None)


async def main():
    await bot.set_my_commands([
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="help", description="Список команд"),
        BotCommand(command="cancel", description="Отменить текущее действие"),
        BotCommand(command="logout", description="Выйти из авторизации"),
    ])
    await dp.start_polling(bot)


if __name__ == '__main__':
    asyncio.run(main())