import os
from dotenv import load_dotenv

load_dotenv()

# Токен бота
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

# Список администраторов (Telegram ID через запятую в ADMIN_USERS)
_admin_raw = os.getenv("ADMIN_USERS", "")
ADMIN_USERS = [int(x.strip()) for x in _admin_raw.split(",") if x.strip().isdigit()]

# ID для отправки уведомлений администраторам
ADMIN_MESSAGE = os.getenv("ADMIN_MESSAGE", "")

COMPANY_NAME = os.getenv("COMPANY_NAME", "Компания")
