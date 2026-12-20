import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite
from astrbot.api import logger

PRIVATE_GROUP = "private"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS meme_usage_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, meme_key TEXT NOT NULL, user_id TEXT NOT NULL,
    group_id TEXT, timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_meme_usage_time ON meme_usage_logs(timestamp);
CREATE TABLE IF NOT EXISTS plugin_group_admins (
    group_id TEXT NOT NULL, user_id TEXT NOT NULL, PRIMARY KEY (group_id, user_id)
);
CREATE TABLE IF NOT EXISTS meme_manager (
    meme_key TEXT NOT NULL, scope TEXT NOT NULL, subject_id TEXT NOT NULL, mode TEXT NOT NULL,
    PRIMARY KEY (meme_key, scope, subject_id)
);
"""


def _timestamp(value: datetime) -> str:
    """与 SQLite CURRENT_TIMESTAMP 保持相同的时区、分隔符和秒精度。"""
    if value.tzinfo is not None:
        value = value.astimezone(UTC)
    return value.strftime("%Y-%m-%d %H:%M:%S")


class StatsRecorder:
    """每个实例使用一条连接，建表、事务与关闭串行，避免跨协程提交。"""

    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def _connection(self, *, write: bool = False):
        """只发布建表成功的连接；写入失败或任务取消时回滚整次操作。"""
        async with self._lock:
            if self._conn is None:
                db = await aiosqlite.connect(self.db_path)
                try:
                    async with db.executescript(_SCHEMA):
                        pass
                except BaseException:
                    await db.close()
                    raise
                self._conn = db
            try:
                yield self._conn
                if write:
                    await self._conn.commit()
            except BaseException:
                if write:
                    await self._conn.rollback()
                raise

    async def initialize(self):
        """在启动阶段提前建立连接，建表失败时让加载方感知。"""
        async with self._connection():
            pass

    async def close(self):
        """等待当前事务完成后关闭，允许之后重新初始化。"""
        async with self._lock:
            if self._conn is not None:
                db, self._conn = self._conn, None
                await db.close()

    async def _rows(self, sql: str, params: tuple) -> list[tuple]:
        async with self._connection() as db, db.execute(sql, params) as cursor:
            return await cursor.fetchall()

    async def _write(self, sql: str, params: tuple) -> bool:
        async with (
            self._connection(write=True) as db,
            db.execute(sql, params) as cursor,
        ):
            return cursor.rowcount > 0

    async def record_usage(self, meme_key: str, user_id: str, group_id: str | None):
        """统计写入失败不影响表情发送。"""
        try:
            await self._write(
                "INSERT INTO meme_usage_logs (meme_key, user_id, group_id) VALUES (?, ?, ?)",
                (meme_key, user_id, group_id or PRIVATE_GROUP),
            )
        except Exception:
            logger.error("写入使用记录失败", exc_info=True)

    async def get_recent_meme_counts(self, start_time: datetime) -> dict[str, int]:
        """在数据库中汇总热门表情，避免把全部调用记录读入内存。"""
        return dict(
            await self._rows(
                "SELECT meme_key, COUNT(*) FROM meme_usage_logs "
                "WHERE timestamp BETWEEN ? AND CURRENT_TIMESTAMP GROUP BY meme_key",
                (_timestamp(start_time),),
            )
        )

    async def usage_counts(
        self,
        starts: list[datetime],
        now: datetime,
        *,
        group_id: str | None,
        user_id: str | None,
        meme_key: str | None,
    ) -> list[tuple[str, int, int]]:
        """返回 (表情、时间段下标、次数)，首尾秒均计入，边界秒归入下一段。"""
        # 时间段由调用方按自然日/月等生成；SQL 只拼固定模板，边界和过滤值均绑定。
        params = [_timestamp(start) for start in starts[1:]]
        bucket = " + ".join("(timestamp >= ?)" for _ in params) or "(0 + 0)"
        sql = f"SELECT meme_key, {bucket} AS bucket, COUNT(*) FROM meme_usage_logs WHERE timestamp BETWEEN ? AND ?"
        params.extend((_timestamp(starts[0]), _timestamp(now)))
        for column, value in (
            ("group_id", group_id),
            ("user_id", user_id),
            ("meme_key", meme_key),
        ):
            if value is not None:
                sql += f" AND {column} = ?"
                params.append(value)
        return await self._rows(sql + " GROUP BY meme_key, bucket", tuple(params))

    async def add_group_admin(self, group_id: str, user_id: str) -> bool:
        return await self._write(
            "INSERT OR IGNORE INTO plugin_group_admins (group_id, user_id) VALUES (?, ?)",
            (group_id, user_id),
        )

    async def remove_group_admin(self, group_id: str, user_id: str) -> bool:
        return await self._write(
            "DELETE FROM plugin_group_admins WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        )

    async def list_group_admins(self, group_id: str) -> list[str]:
        rows = await self._rows(
            "SELECT user_id FROM plugin_group_admins WHERE group_id = ? ORDER BY user_id",
            (group_id,),
        )
        return [row[0] for row in rows]

    async def is_plugin_group_admin(self, group_id: str, user_id: str) -> bool:
        return bool(
            await self._rows(
                "SELECT 1 FROM plugin_group_admins WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )
        )

    async def set_enabled(self, meme_key: str, *, enabled: bool, group_id: str | None):
        """group_id=None 设置全局默认；本群启用仅在全局白名单模式下需要例外。"""
        async with self._connection(write=True) as db:
            if group_id is None:
                scope, subject, mode = "global", "*", "white"
                if enabled:
                    # 恢复全局默认后，清除之前的放行例外，保留各群主动禁用规则。
                    await db.execute(
                        "DELETE FROM meme_manager WHERE meme_key = ? AND mode = 'white'",
                        (meme_key,),
                    )
                    return
            else:
                scope, subject, mode = "group", group_id, "black"
                if enabled:
                    await db.execute(
                        "DELETE FROM meme_manager WHERE meme_key = ? AND scope = 'group' AND subject_id = ?",
                        (meme_key, group_id),
                    )
                    await db.execute(
                        "INSERT INTO meme_manager (meme_key, scope, subject_id, mode) "
                        "SELECT ?, 'group', ?, 'white' WHERE EXISTS ("
                        "SELECT 1 FROM meme_manager WHERE meme_key = ? AND scope = 'global' AND mode = 'white')",
                        (meme_key, group_id, meme_key),
                    )
                    return
            await db.execute(
                "INSERT OR REPLACE INTO meme_manager (meme_key, scope, subject_id, mode) VALUES (?, ?, ?, ?)",
                (meme_key, scope, subject, mode),
            )

    async def get_manager_list(
        self, group_id: str | None, meme_key: str | None = None
    ) -> list[tuple[str, str, str]]:
        """按全局、本群顺序返回规则，供列表与单个表情使用同一判定。"""
        sql = "SELECT meme_key, scope, mode FROM meme_manager WHERE (scope = 'global' OR (scope = 'group' AND subject_id = ?))"
        params = (group_id or None,)
        if meme_key is not None:
            sql += " AND meme_key = ?"
            params += (meme_key,)
        return await self._rows(sql + " ORDER BY scope = 'group', meme_key", params)

    async def get_disabled_meme_keys(
        self, group_id: str | None, meme_key: str | None = None
    ) -> set[str]:
        """本群规则优先于全局默认，私聊只应用全局规则。"""
        disabled = set()
        for key, scope, mode in await self.get_manager_list(group_id, meme_key):
            if (scope == "global" and mode == "white") or (
                scope == "group" and mode == "black"
            ):
                disabled.add(key)
            elif scope == "group" and mode == "white":
                disabled.discard(key)
        return disabled

    async def is_meme_disabled(self, meme_key: str, group_id: str | None) -> bool:
        return meme_key in await self.get_disabled_meme_keys(group_id, meme_key)
