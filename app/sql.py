import sqlite3
import datetime
import json
import hashlib
import secrets
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

DB_PATH = 'app/database.db'
ASTANA_TZ = ZoneInfo("Asia/Almaty")

def parse_to_moscow_naive(dt_input: datetime.datetime | str | None) -> datetime.datetime:
    """
    Преобразует входное значение во время Астаны (naive, без tzinfo).
    Если входное значение None или некорректно — возвращает текущее время Астаны.
    Строки парсятся автоматически; для naive datetime предполагается UTC; для aware — конвертация в Астану.
    """
    if not dt_input:
        return datetime.datetime.now(ASTANA_TZ).replace(tzinfo=None)

    if isinstance(dt_input, str):
        try:
            # Если строка в формате "YYYY-MM-DD HH:MM:SS", считаем её AST (naive)
            dt = datetime.datetime.strptime(dt_input, "%Y-%m-%d %H:%M:%S")
            return dt  # Возвращаем как есть, без преобразования
        except ValueError:
            try:
                # Пробуем ISO-формат с временной зоной
                dt = datetime.datetime.fromisoformat(dt_input.replace("Z", "+00:00"))
            except ValueError:
                return datetime.datetime.now(ASTANA_TZ).replace(tzinfo=None)
    else:
        dt = dt_input

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(ASTANA_TZ).replace(tzinfo=None)

def execute_query(query: str, params: tuple | None = None, fetch_one: bool = False) -> list[tuple] | tuple | None:
    """
    Выполняет SQL-запрос и возвращает результаты.
    Если fetch_one=True — возвращает одну строку или None. Иначе — все строки.
    Фиксирует изменения (commit) только для не-SELECT запросов.
    """
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute(query, params or ())
        q = query.strip().upper()
        # PRAGMA тоже возвращает строки, как SELECT
        if q.startswith("SELECT") or q.startswith("PRAGMA"):
            result = cursor.fetchone() if fetch_one else cursor.fetchall()
        else:
            conn.commit()
            result = None
        return result


def _get_table_columns(table_name: str) -> set[str]:
    rows = execute_query(f"PRAGMA table_info({table_name})") or []
    return {r[1] for r in rows}  # r[1] = column name


def _ensure_column(table_name: str, column_name: str, column_ddl: str) -> None:
    """
    Добавляет колонку в таблицу, если её ещё нет.
    column_ddl: например "TEXT", "INTEGER DEFAULT 0"
    """
    cols = _get_table_columns(table_name)
    if column_name in cols:
        return
    execute_query(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_ddl}")

def create_tables():
    """
    Создает таблицы базы данных, если они еще не существуют.
    """
    users = '''
        CREATE TABLE IF NOT EXISTS users (
            tg_id INTEGER PRIMARY KEY,
            data_reg TEXT,
            organization TEXT,
            organization_adress TEXT,
            organization_inn TEXT,
            organization_phone TEXT,
            history_ticket TEXT,
            data_ticket TEXT,
            user_name TEXT
        )
    '''
    ticket = '''
        CREATE TABLE IF NOT EXISTS ticket (
            number_ticket INTEGER PRIMARY KEY AUTOINCREMENT,
            tg_id_ticket INTEGER,
            organization TEXT,
            addres_ticket TEXT,
            message_ticket TEXT,
            time_ticket TEXT,
            state_ticket TEXT,
            ticket_comm TEXT
        )
    '''

    ticket_messages = '''
        CREATE TABLE IF NOT EXISTS ticket_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id INTEGER NOT NULL,
            sender_id INTEGER NOT NULL,
            sender_role TEXT NOT NULL,
            text TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(ticket_id) REFERENCES ticket(number_ticket)
        )
    '''

    companies = '''
        CREATE TABLE IF NOT EXISTS companies (
            id   INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE
        )
    '''

    execute_query(users)
    execute_query(ticket)
    execute_query(ticket_messages)
    execute_query(companies)

    # Если таблица companies пуста — заполняем базовым списком
    base_companies = [
        "КУА АЛМАЛЫ",
        "ААТД",
        "KDC",
        "КФК",
        "МедИнвестГрупп Казахстан",
        "Medeu Park Hotel",
        "Q Capital Ltd",
        "Алекс",
        "АТЦ Галерея",
        "КазСтройПроект-А",
        "КНК Кемикал",
        "Компания Си Пи Ритейл",
        "Мейрим",
        "Рахат Палас",
        "СПП",
    ]
    row = execute_query("SELECT COUNT(*) FROM companies", fetch_one=True)
    count = row[0] if row else 0
    if count == 0:
        for name in base_companies:
            execute_query(
                "INSERT OR IGNORE INTO companies (name) VALUES (?)",
                (name,),
            )

    # Миграции (мягко добавляем недостающие колонки)
    _ensure_column("users", "email", "TEXT")
    _ensure_column("users", "email_verified", "INTEGER DEFAULT 0")
    _ensure_column("users", "email_verified_at", "TEXT")

    # Рейтинг (используется в main.py)
    _ensure_column("ticket", "rating", "TEXT")

    # Вложения в переписке (фото и файлы)
    _ensure_column("ticket_messages", "media_type", "TEXT")
    _ensure_column("ticket_messages", "file_id", "TEXT")

    # Таблица для одноразовых кодов верификации email
    email_verifications = '''
        CREATE TABLE IF NOT EXISTS email_verifications (
            tg_id INTEGER PRIMARY KEY,
            email TEXT NOT NULL,
            code_hash TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            attempts INTEGER DEFAULT 0,
            created_at TEXT NOT NULL
        )
    '''
    execute_query(email_verifications)


def get_all_companies() -> list[str]:
    """
    Возвращает список названий компаний, отсортированных по имени.
    """
    rows = execute_query(
        "SELECT name FROM companies ORDER BY name ASC"
    ) or []
    return [r[0] for r in rows]

def add_user(tg_id: int, data_reg: str, organization: str, organization_adress: str,
             organization_inn: str, organization_phone: str, history_ticket: str = "",
             data_ticket: str = "", user_name: str = "") -> None:
    """Добавляет нового пользователя в базу данных."""
    query = '''INSERT INTO users (tg_id, data_reg, organization, organization_adress,
                                 organization_inn, organization_phone, history_ticket,
                                 data_ticket, user_name)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)'''
    execute_query(query, (tg_id, data_reg, organization, organization_adress,
                         organization_inn, organization_phone, history_ticket,
                         data_ticket, user_name))

def get_user_by_id(tg_id: int) -> dict | None:
    """Возвращает информацию о пользователе по Telegram ID."""
    query = "SELECT * FROM users WHERE tg_id = ?"
    row = execute_query(query, (tg_id,), fetch_one=True)
    if row:
        return {
            'tg_id': row[0],
            'data_reg': row[1],
            'organization': row[2],
            'organization_adress': row[3],
            'organization_inn': row[4],
            'organization_phone': row[5],
            'history_ticket': row[6],
            'data_ticket': row[7],
            'user_name': row[8],
            'email': row[9] if len(row) > 9 else None,
            'email_verified': row[10] if len(row) > 10 else 0,
            'email_verified_at': row[11] if len(row) > 11 else None,
        }
    return None

_ALLOWED_USER_FIELDS = {
    'organization', 'organization_adress', 'organization_inn',
    'organization_phone', 'history_ticket', 'data_ticket', 'user_name',
    'email', 'email_verified', 'email_verified_at',
}

def update_user_field(tg_id: int, field_name: str, value: str) -> None:
    """Обновляет указанное поле пользователя."""
    if field_name not in _ALLOWED_USER_FIELDS:
        raise ValueError(f"Недопустимое поле: {field_name}")
    query = f"UPDATE users SET {field_name} = ? WHERE tg_id = ?"
    execute_query(query, (value, tg_id))

def add_ticket(tg_id_ticket: int, organization: str, addres_ticket: str, message_ticket: str,
               time_ticket: str, state_ticket: str, ticket_comm: str) -> int:
    """Добавляет новый тикет в базу данных. Возвращает ID созданного тикета."""
    query = '''
        INSERT INTO ticket (tg_id_ticket, organization, addres_ticket, message_ticket,
                           time_ticket, state_ticket, ticket_comm)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    '''
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute(query, (tg_id_ticket, organization, addres_ticket, message_ticket,
                               time_ticket, state_ticket, ticket_comm))
        conn.commit()
        return cursor.lastrowid

def get_last_ticket_number() -> int:
    """Возвращает номер последнего тикета."""
    query = "SELECT number_ticket FROM ticket ORDER BY number_ticket DESC LIMIT 1"
    row = execute_query(query, fetch_one=True)
    return row[0] if row else 0

def get_ticket_count(tg_id: int | None, status: str) -> int:
    """Возвращает количество тикетов с указанным статусом. Если tg_id=None — для всех пользователей."""
    query = "SELECT COUNT(*) FROM ticket WHERE state_ticket = ?"
    params = (status,)
    if tg_id is not None:
        query += " AND tg_id_ticket = ?"
        params = (status, tg_id)
    row = execute_query(query, params, fetch_one=True)
    return row[0] if row else 0

def get_tickets_in_progress_by_user_id(tg_id: int) -> list[tuple]:
    """Возвращает список тикетов пользователя в статусе "В работе"."""
    query = "SELECT * FROM ticket WHERE tg_id_ticket = ? AND state_ticket = ?"
    return execute_query(query, (tg_id, "В работе"))

def get_all_tickets_in_progress() -> list[tuple]:
    """Возвращает список всех тикетов в статусе "В работе"."""
    return execute_query("SELECT * FROM ticket WHERE state_ticket = ?", ("В работе",))

def get_ticket_info(ticket_id: int) -> tuple | None:
    """Возвращает информацию о тикете по его номеру."""
    return execute_query("SELECT * FROM ticket WHERE number_ticket = ?", (ticket_id,), fetch_one=True)

def update_ticket_status(ticket_id: int, new_status: str) -> None:
    """Обновляет статус тикета."""
    execute_query("UPDATE ticket SET state_ticket = ? WHERE number_ticket = ?", (new_status, ticket_id))
def update_ticket_rating(ticket_id: int, rating: str) -> None:
    """Обновляет оценку тикета."""
    execute_query("UPDATE ticket SET rating = ? WHERE number_ticket = ?", (rating, ticket_id))

def get_completed_tickets_by_user(tg_id: int) -> list[tuple]:
    """Возвращает список завершенных тикетов пользователя."""
    return execute_query("SELECT * FROM ticket WHERE tg_id_ticket = ? AND state_ticket = ?",
                        (tg_id, "Завершена"))

def update_ticket_comment(ticket_id: int, ticket_comm: str) -> bool:
    """Обновляет комментарий существующего тикета."""
    execute_query("UPDATE ticket SET ticket_comm = ? WHERE number_ticket = ?", (ticket_comm, ticket_id))
    return True

def read_ticket_comment(ticket_id: int) -> str | None:
    """Читает комментарий существующего тикета."""
    row = execute_query("SELECT ticket_comm FROM ticket WHERE number_ticket = ?", (ticket_id,), fetch_one=True)
    return row[0] if row else None


def add_ticket_message(
    ticket_id: int,
    sender_id: int,
    sender_role: str,
    text: str,
    created_at: str,
    media_type: Optional[str] = None,
    file_id: Optional[str] = None,
) -> None:
    """
    Добавляет сообщение в переписку по тикету.
    sender_role: 'user' или 'admin'
    media_type: 'photo', 'document' или None
    file_id: Telegram file_id или None
    """
    query = '''
        INSERT INTO ticket_messages (ticket_id, sender_id, sender_role, text, created_at, media_type, file_id)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    '''
    execute_query(query, (ticket_id, sender_id, sender_role, text, created_at, media_type, file_id))


def get_ticket_messages(ticket_id: int) -> list[tuple]:
    """
    Возвращает список сообщений по тикету, отсортированный по времени.
    Структура кортежа:
        (id, ticket_id, sender_id, sender_role, text, created_at, media_type, file_id)
    """
    query = '''
        SELECT id, ticket_id, sender_id, sender_role, text, created_at, media_type, file_id
        FROM ticket_messages
        WHERE ticket_id = ?
        ORDER BY created_at ASC, id ASC
    '''
    return execute_query(query, (ticket_id,))


def set_user_email_verified(tg_id: int, email: str, verified_at: str) -> None:
    execute_query(
        "UPDATE users SET email = ?, email_verified = 1, email_verified_at = ? WHERE tg_id = ?",
        (email, verified_at, tg_id),
    )


def set_user_email_unverified(tg_id: int, email: str) -> None:
    execute_query(
        "UPDATE users SET email = ?, email_verified = 0, email_verified_at = NULL WHERE tg_id = ?",
        (email, tg_id),
    )


def get_email_verification(tg_id: int) -> dict | None:
    row = execute_query(
        "SELECT tg_id, email, code_hash, expires_at, attempts, created_at FROM email_verifications WHERE tg_id = ?",
        (tg_id,),
        fetch_one=True,
    )
    if not row:
        return None
    return {
        "tg_id": row[0],
        "email": row[1],
        "code_hash": row[2],
        "expires_at": row[3],
        "attempts": row[4],
        "created_at": row[5],
    }


def upsert_email_verification(tg_id: int, email: str, code_hash: str, expires_at: str, created_at: str) -> None:
    # attempts сбрасываем при новой отправке
    execute_query(
        """
        INSERT INTO email_verifications (tg_id, email, code_hash, expires_at, attempts, created_at)
        VALUES (?, ?, ?, ?, 0, ?)
        ON CONFLICT(tg_id) DO UPDATE SET
            email=excluded.email,
            code_hash=excluded.code_hash,
            expires_at=excluded.expires_at,
            attempts=0,
            created_at=excluded.created_at
        """.strip(),
        (tg_id, email, code_hash, expires_at, created_at),
    )


def increment_email_verification_attempts(tg_id: int) -> None:
    execute_query("UPDATE email_verifications SET attempts = attempts + 1 WHERE tg_id = ?", (tg_id,))


def delete_email_verification(tg_id: int) -> None:
    execute_query("DELETE FROM email_verifications WHERE tg_id = ?", (tg_id,))


def hash_verification_code(code: str, salt: str) -> str:
    return hashlib.sha256((salt + code).encode("utf-8")).hexdigest()


def generate_verification_code(length: int = 6) -> str:
    # 6 цифр по умолчанию
    if length <= 0:
        length = 6
    max_value = 10 ** length
    return str(secrets.randbelow(max_value)).zfill(length)