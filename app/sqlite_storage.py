import json
import sqlite3
import asyncio
from typing import Any, Dict, Optional

from aiogram.fsm.storage.base import BaseStorage, StorageKey, StateType


class SQLiteStorage(BaseStorage):
    """
    FSM-хранилище на SQLite. Не требует дополнительных зависимостей.
    Данные сохраняются в файл и переживают перезапуск бота.
    """

    def __init__(self, db_path: str = "app/fsm_storage.db") -> None:
        self._db_path = db_path
        self._lock = asyncio.Lock()
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(self._db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS fsm_storage (
                    key   TEXT PRIMARY KEY,
                    state TEXT,
                    data  TEXT NOT NULL DEFAULT '{}'
                )
            """)
            conn.commit()

    @staticmethod
    def _make_key(key: StorageKey) -> str:
        return f"{key.bot_id}:{key.chat_id}:{key.user_id}"

    # ---------- state ----------

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        state_str: Optional[str]
        if state is None:
            state_str = None
        elif isinstance(state, str):
            state_str = state
        else:
            state_str = state.state  # объект State → строка "Group:name"

        k = self._make_key(key)
        loop = asyncio.get_running_loop()
        async with self._lock:
            await loop.run_in_executor(None, self._set_state_sync, k, state_str)

    def _set_state_sync(self, key: str, state: Optional[str]) -> None:
        with sqlite3.connect(self._db_path) as conn:
            conn.execute("""
                INSERT INTO fsm_storage (key, state, data)
                VALUES (?, ?, '{}')
                ON CONFLICT(key) DO UPDATE SET state = excluded.state
            """, (key, state))
            conn.commit()

    async def get_state(self, key: StorageKey) -> Optional[str]:
        k = self._make_key(key)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._get_state_sync, k)

    def _get_state_sync(self, key: str) -> Optional[str]:
        with sqlite3.connect(self._db_path) as conn:
            row = conn.execute(
                "SELECT state FROM fsm_storage WHERE key = ?", (key,)
            ).fetchone()
            return row[0] if row else None

    # ---------- data ----------

    async def set_data(self, key: StorageKey, data: Dict[str, Any]) -> None:
        k = self._make_key(key)
        data_json = json.dumps(data, ensure_ascii=False)
        loop = asyncio.get_running_loop()
        async with self._lock:
            await loop.run_in_executor(None, self._set_data_sync, k, data_json)

    def _set_data_sync(self, key: str, data_json: str) -> None:
        with sqlite3.connect(self._db_path) as conn:
            conn.execute("""
                INSERT INTO fsm_storage (key, state, data)
                VALUES (?, NULL, ?)
                ON CONFLICT(key) DO UPDATE SET data = excluded.data
            """, (key, data_json))
            conn.commit()

    async def get_data(self, key: StorageKey) -> Dict[str, Any]:
        k = self._make_key(key)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._get_data_sync, k)

    def _get_data_sync(self, key: str) -> Dict[str, Any]:
        with sqlite3.connect(self._db_path) as conn:
            row = conn.execute(
                "SELECT data FROM fsm_storage WHERE key = ?", (key,)
            ).fetchone()
            if row and row[0]:
                return json.loads(row[0])
            return {}

    # ---------- lifecycle ----------

    async def close(self) -> None:
        pass
