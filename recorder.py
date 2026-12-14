import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple, Union

import aiosqlite
from astrbot.api import logger

class StatsRecorder:
    """负责管理插件的数据库读写（使用持久化连接和懒加载）"""

    def __init__(self, db_path: Union[str, Path]):
        self.db_path = str(db_path)
        self._conn: Optional[aiosqlite.Connection] = None
        self._lock = asyncio.Lock()
        # 初始化状态标志
        self._initialized = False

    async def _get_connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            self._conn = await aiosqlite.connect(self.db_path)
        return self._conn

    async def close(self):
        if self._conn:
            await self._conn.close()
            self._conn = None
            self._initialized = False
            logger.info("数据库连接已成功关闭。")
            
    async def _initialize_db(self):
        """私有的初始化数据库方法，只负责建表"""
        try:
            db = await self._get_connection()
            await db.execute("""
                CREATE TABLE IF NOT EXISTS meme_usage_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, meme_key TEXT NOT NULL, user_id TEXT NOT NULL,
                    group_id TEXT, timestamp DATETIME DEFAULT CURRENT_TIMESTAMP);
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS plugin_group_admins (
                    group_id TEXT NOT NULL, user_id TEXT NOT NULL, PRIMARY KEY (group_id, user_id));
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS meme_manager (
                    meme_key TEXT NOT NULL, scope TEXT NOT NULL, subject_id TEXT NOT NULL, mode TEXT NOT NULL,
                    PRIMARY KEY (meme_key, scope, subject_id));
            """)
            await db.commit()
            logger.info(f"数据库于 {self.db_path} 初始化完成。")
            self._initialized = True
        except Exception as e:
            logger.error(f"插件数据库自动建表失败: {e}")

    async def initialize(self):
        """公开的初始化入口：供插件 initialize() 生命周期钩子提前建表，避免首个请求才建表。"""
        await self._ensure_initialized()

    async def _ensure_initialized(self):
        """守护函数：确保在执行任何操作前，数据库已初始化"""
        if not self._initialized:
            async with self._lock:
                # 再次检查，防止在等待锁的过程中，其他协程已经完成了初始化
                if not self._initialized:
                    await self._initialize_db()

    # --- 所有公开的数据库操作方法，都需要先调用守护函数 ---
    
    async def record_usage(self, meme_key: str, user_id: str, group_id: Optional[str]):
        await self._ensure_initialized()
        try:
            db = await self._get_connection()
            await db.execute(
                "INSERT INTO meme_usage_logs (meme_key, user_id, group_id) VALUES (?, ?, ?)",
                (meme_key, user_id, group_id or "private")
            )
            await db.commit()
        except Exception as e:
            logger.error(f"写入使用记录失败: {e}")

    async def get_stats_records(self, query: str, params: tuple) -> List[Tuple]:
        await self._ensure_initialized()
        db = await self._get_connection()
        cursor = await db.execute(query, params)
        return await cursor.fetchall()

    async def get_recent_meme_keys(self, start_time: datetime) -> List[str]:
        await self._ensure_initialized()
        db = await self._get_connection()
        if start_time.tzinfo is not None:
            start_str = start_time.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        else:
            start_str = start_time.strftime("%Y-%m-%d %H:%M:%S")
        cursor = await db.execute("SELECT meme_key FROM meme_usage_logs WHERE timestamp >= ?", (start_str,))
        rows = await cursor.fetchall()
        return [row[0] for row in rows]

    async def add_group_admin(self, group_id: str, user_id: str):
        await self._ensure_initialized()
        db = await self._get_connection()
        await db.execute("INSERT OR IGNORE INTO plugin_group_admins (group_id, user_id) VALUES (?, ?)", (group_id, user_id))
        await db.commit()

    async def remove_group_admin(self, group_id: str, user_id: str):
        await self._ensure_initialized()
        db = await self._get_connection()
        await db.execute("DELETE FROM plugin_group_admins WHERE group_id = ? AND user_id = ?", (group_id, user_id))
        await db.commit()

    async def list_group_admins(self, group_id: str) -> List[str]:
        await self._ensure_initialized()
        db = await self._get_connection()
        cursor = await db.execute("SELECT user_id FROM plugin_group_admins WHERE group_id = ?", (group_id,))
        rows = await cursor.fetchall()
        return [row[0] for row in rows]

    async def is_plugin_group_admin(self, group_id: str, user_id: str) -> bool:
        await self._ensure_initialized()
        db = await self._get_connection()
        cursor = await db.execute("SELECT 1 FROM plugin_group_admins WHERE group_id = ? AND user_id = ?", (group_id, user_id))
        return await cursor.fetchone() is not None

    async def is_meme_whitelisted(self, meme_key: str) -> bool:
        await self._ensure_initialized()
        db = await self._get_connection()
        cursor = await db.execute("SELECT 1 FROM meme_manager WHERE meme_key = ? AND scope = 'global' AND mode = 'white'", (meme_key,))
        return await cursor.fetchone() is not None

    async def set_meme_mode(self, meme_key: str, scope: str, subject_id: str, mode: str):
        await self._ensure_initialized()
        db = await self._get_connection()
        await db.execute("INSERT OR REPLACE INTO meme_manager (meme_key, scope, subject_id, mode) VALUES (?, ?, ?, ?)", (meme_key, scope, subject_id, mode))
        await db.commit()

    async def remove_meme_rule(self, meme_key: str, scope: str, subject_id: str):
        await self._ensure_initialized()
        db = await self._get_connection()
        await db.execute("DELETE FROM meme_manager WHERE meme_key = ? AND scope = ? AND subject_id = ?", (meme_key, scope, subject_id))
        await db.commit()
            
    async def get_manager_list(self, group_id: str) -> List[Tuple[str, str, str]]:
        await self._ensure_initialized()
        db = await self._get_connection()
        cursor = await db.execute("SELECT meme_key, scope, mode FROM meme_manager WHERE (scope = 'group' AND subject_id = ?) OR scope = 'global'", (group_id,))
        return await cursor.fetchall()
            
    async def is_meme_disabled(self, meme_key: str, group_id: Optional[str]) -> bool:
        await self._ensure_initialized()
        db = await self._get_connection()
        cursor = await db.execute("SELECT mode FROM meme_manager WHERE meme_key = ? AND scope = 'global'", (meme_key,))
        global_rule = await cursor.fetchone()
        group_rule = None
        if group_id:
            cursor = await db.execute("SELECT mode FROM meme_manager WHERE meme_key = ? AND scope = 'group' AND subject_id = ?", (meme_key, group_id))
            group_rule = await cursor.fetchone()
        if global_rule and global_rule[0] == 'white':
            return not (group_rule and group_rule[0] == 'white')
        else:
            return bool(group_rule and group_rule[0] == 'black')
