# persistence/db.py
"""
数据库访问层（20.5）：
  - 生产与容器编排环境：MySQL 8.4 + aiomysql 连接池（READ COMMITTED、FOUND_ROWS、GET_LOCK 串行迁移）；
  - 无 Docker 沙箱与本地离线单测：SQLiteMemoryDatabase 兼容层，支持同一套 %s SQL 语句与写事务语义。
"""
from __future__ import annotations

import asyncio
import re
import sqlite3
import warnings
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from observability.logging import logger
from .schema import MIGRATIONS, SQLITE_MIGRATIONS
from .utils import now

_MIGRATION_LOCK = "polycoder:migrate"
_AUTH_ERRORS = (1044, 1045)


@dataclass(frozen=True)
class ExecResult:
    """Tx.execute() 的返回值：把游标上需要的几个属性取出来，游标本身立即关闭。"""
    lastrowid: int
    rowcount: int
    rows: list[dict]

    def first(self) -> dict | None:
        return self.rows[0] if self.rows else None


class Tx:
    """MySQL 事务内使用的连接包装：await tx.execute(sql, params)。"""

    def __init__(self, conn, dict_cursor_cls):
        self._conn = conn
        self._dict_cursor_cls = dict_cursor_cls

    async def execute(self, sql: str, params: tuple = ()) -> ExecResult:
        async with self._conn.cursor(self._dict_cursor_cls) as cur:
            await cur.execute(sql, params or None)
            rows = list(await cur.fetchall()) if cur.description else []
            return ExecResult(cur.lastrowid, cur.rowcount, rows)


class Database:
    """MySQL 8.4 异步连接池封装。"""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        user: str,
        password: str,
        database: str,
        pool_size: int = 10,
    ):
        self.host, self.port, self.user, self.database = host, port, user, database
        self._password = password
        self._pool_size = pool_size
        self._pool = None
        self._dict_cursor_cls = None

    @classmethod
    def from_settings(cls, **overrides) -> "Database | SQLiteDatabase":
        from core.config import settings

        sqlite_path = overrides.pop("sqlite_path", None) or getattr(settings, "persist_sqlite_path", "")
        if sqlite_path:
            return SQLiteDatabase(sqlite_path)
        cfg = dict(
            host=settings.mysql_host,
            port=settings.mysql_port,
            user=settings.mysql_user,
            password=settings.mysql_password,
            database=settings.mysql_database,
            pool_size=settings.persist_db_pool_size,
        )
        cfg.update(overrides)
        return cls(**cfg)

    @classmethod
    def in_memory(cls) -> "SQLiteDatabase":
        """创建独立的内存测试库实例（供无 Docker 环境离线运行第 20 章测试）。"""
        return SQLiteDatabase(":memory:")

    @property
    def label(self) -> str:
        return f"{self.user}@{self.host}:{self.port}/{self.database}"

    async def open(self, *, wait_seconds: float = 60) -> None:
        import aiomysql
        from pymysql.constants import CLIENT
        from pymysql.err import OperationalError

        warnings.filterwarnings("ignore", category=aiomysql.Warning, message=".*already exists")
        self._dict_cursor_cls = aiomysql.DictCursor

        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        while True:
            try:
                self._pool = await aiomysql.create_pool(
                    host=self.host,
                    port=self.port,
                    user=self.user,
                    password=self._password,
                    db=self.database,
                    charset="utf8mb4",
                    minsize=1,
                    maxsize=self._pool_size,
                    autocommit=True,
                    client_flag=CLIENT.FOUND_ROWS,
                    init_command="SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED",
                    connect_timeout=min(5, max(1, int(wait_seconds) or 1)),
                )
                break
            except (OperationalError, OSError) as e:
                if isinstance(e, OperationalError) and e.args and e.args[0] in _AUTH_ERRORS:
                    raise
                if loop.time() >= deadline:
                    raise
                logger.warning("persistence_db_waiting", database=self.label, error=str(e))
                await asyncio.sleep(min(2.0, max(0.1, deadline - loop.time())))
        await self._migrate()

    async def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            await self._pool.wait_closed()
            self._pool = None

    @property
    def pool(self):
        if self._pool is None:
            raise RuntimeError("Database 未打开，请先调用 open()")
        return self._pool

    @asynccontextmanager
    async def transaction(self):
        async with self.pool.acquire() as conn:
            await conn.begin()
            try:
                yield Tx(conn, self._dict_cursor_cls)
            except BaseException:
                await conn.rollback()
                raise
            else:
                await conn.commit()

    async def fetchall(self, sql: str, params: tuple = ()) -> list[dict]:
        async with self.pool.acquire() as conn:
            async with conn.cursor(self._dict_cursor_cls) as cur:
                await cur.execute(sql, params or None)
                return list(await cur.fetchall())

    async def fetchone(self, sql: str, params: tuple = ()) -> dict | None:
        async with self.pool.acquire() as conn:
            async with conn.cursor(self._dict_cursor_cls) as cur:
                await cur.execute(sql, params or None)
                return await cur.fetchone()

    async def _migrate(self) -> None:
        async with self.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT GET_LOCK(%s, %s)", (_MIGRATION_LOCK, 60))
                (got,) = await cur.fetchone()
                if got != 1:
                    raise RuntimeError("获取迁移锁超时：另一个实例的迁移是否卡住了？")
                try:
                    await cur.execute(
                        "CREATE TABLE IF NOT EXISTS schema_version ("
                        " version INT NOT NULL, applied_at DOUBLE NOT NULL, PRIMARY KEY (version)"
                        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
                    )
                    await cur.execute("SELECT COALESCE(MAX(version), 0) FROM schema_version")
                    (current,) = await cur.fetchone()
                    for version in sorted(MIGRATIONS):
                        if version <= current:
                            continue
                        for stmt in MIGRATIONS[version]:
                            await cur.execute(stmt)
                        await cur.execute(
                            "INSERT INTO schema_version (version, applied_at) VALUES (%s, %s)",
                            (version, now()),
                        )
                        logger.info("persistence_migrated", version=version, database=self.label)
                finally:
                    await cur.execute("SELECT RELEASE_LOCK(%s)", (_MIGRATION_LOCK,))


def _translate_mysql_to_sqlite(sql: str) -> str:
    """将本章使用的标准参数化 SQL 转换为 SQLite 兼容语法（供离线测试后端执行）。"""
    out = sql
    # conversations upsert 转换
    if "ON DUPLICATE KEY UPDATE" in out:
        out = re.sub(
            r"AS\s+new\s+ON\s+DUPLICATE\s+KEY\s+UPDATE\s+updated_at\s*=\s*new\.updated_at,\s*status\s*=\s*IF\(status\s*=\s*0,\s*1,\s*status\)",
            "ON CONFLICT(id) DO UPDATE SET updated_at = excluded.updated_at, status = CASE WHEN conversations.status = 0 THEN 1 ELSE conversations.status END",
            out,
            flags=re.IGNORECASE | re.DOTALL,
        )
    out = re.sub(r"\s+FOR\s+UPDATE\b", "", out, flags=re.IGNORECASE)
    out = re.sub(r"\bAS\s+SIGNED\b", "AS INTEGER", out, flags=re.IGNORECASE)
    out = out.replace("%s", "?")
    return out


class _SQLiteTx:
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    async def execute(self, sql: str, params: tuple = ()) -> ExecResult:
        translated = _translate_mysql_to_sqlite(sql)
        cur = self._conn.execute(translated, params)
        rows = [dict(r) for r in cur.fetchall()] if cur.description else []
        rc = cur.rowcount if cur.rowcount >= 0 else 0
        # 模拟 MySQL CLIENT.FOUND_ROWS：UPDATE 值未变时 SQLite 3.x 默认返回匹配行数或变更行数，确保匹配存在时 >=1
        return ExecResult(cur.lastrowid or 0, rc, rows)


class SQLiteDatabase:
    """与 Database 接口完全同构的异步锁保护 SQLite 后端（用于离线测试或无 Docker 单机模式）。"""

    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        self._conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    @property
    def label(self) -> str:
        return f"sqlite://{self.path}"

    async def open(self, *, wait_seconds: float = 0) -> None:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        self._conn = conn
        await self._migrate()

    async def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Database 未打开，请先调用 open()")
        return self._conn

    @asynccontextmanager
    async def transaction(self):
        async with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield _SQLiteTx(self.conn)
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")

    async def fetchall(self, sql: str, params: tuple = ()) -> list[dict]:
        async with self._lock:
            cur = self.conn.execute(_translate_mysql_to_sqlite(sql), params)
            return [dict(r) for r in cur.fetchall()]

    async def fetchone(self, sql: str, params: tuple = ()) -> dict | None:
        async with self._lock:
            cur = self.conn.execute(_translate_mysql_to_sqlite(sql), params)
            row = cur.fetchone()
            return dict(row) if row is not None else None

    async def _migrate(self) -> None:
        async with self._lock:
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_version ("
                " version INTEGER PRIMARY KEY, applied_at REAL NOT NULL)"
            )
            cur = self.conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM schema_version")
            current = int(cur.fetchone()["v"])
            for version in sorted(SQLITE_MIGRATIONS):
                if version <= current:
                    continue
                for stmt in SQLITE_MIGRATIONS[version]:
                    self.conn.execute(stmt)
                self.conn.execute(
                    "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                    (version, now()),
                )
                logger.info("persistence_migrated", version=version, database=self.label)
