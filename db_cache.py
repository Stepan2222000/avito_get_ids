"""Utilities for loading already processed listing ids from PostgreSQL."""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from typing import Iterable, Sequence

import asyncpg


LOGGER = logging.getLogger("seller_parser.db_cache")

MAX_DB_CONCURRENCY = 20
TARGET_ROWS_PER_CHUNK = 50_000


@dataclass(frozen=True)
class DbConfig:
    """Holds connection parameters for PostgreSQL."""

    host: str
    port: int
    database: str
    user: str
    password: str

    def as_connect_kwargs(self) -> dict[str, object]:
        return {
            "host": self.host,
            "port": self.port,
            "database": self.database,
            "user": self.user,
            "password": self.password,
        }


@dataclass(frozen=True)
class TableQuery:
    schema: str
    table: str
    column: str

    @property
    def name(self) -> str:
        return f"{self.schema}.{self.table}"


class ExistingItemsCache:
    """In-memory store of already saved listing identifiers."""

    __slots__ = ("_known_ids", "_lock")

    def __init__(self, known_ids: Iterable[int]):
        self._known_ids: set[int] = {int(item_id) for item_id in known_ids}
        self._lock = asyncio.Lock()

    async def filter_new(self, item_ids: Iterable[int]) -> list[int]:
        """Return only ids that are not yet cached and append them to the cache."""

        candidate_ids = [int(item_id) for item_id in item_ids if item_id is not None]
        async with self._lock:
            fresh_ids = [item_id for item_id in candidate_ids if item_id not in self._known_ids]
            if fresh_ids:
                self._known_ids.update(fresh_ids)
        return fresh_ids

    @property
    def size(self) -> int:
        return len(self._known_ids)


async def load_existing_items_cache(
    config: DbConfig,
    *,
    queries: Sequence[TableQuery] | None = None,
) -> ExistingItemsCache:
    """Fetch ids from configured tables and build a cache using parallel chunks."""

    table_queries = queries or (
        TableQuery(schema="public", table="special_model_data", column="id"),
        TableQuery(schema="new", table="listings", column="item_id"),
    )
    print("[DB] Подключаемся к PostgreSQL...", flush=True)
    try:
        pool = await asyncpg.create_pool(
            **config.as_connect_kwargs(),
            min_size=1,
            max_size=MAX_DB_CONCURRENCY,
        )
    except Exception as exc:
        LOGGER.error("Не удалось подключиться к PostgreSQL: %s", exc)
        raise
    print("[DB] Соединение установлено", flush=True)

    semaphore = asyncio.Semaphore(MAX_DB_CONCURRENCY)

    try:
        results = await asyncio.gather(
            *(
                _load_table_ids(pool, semaphore, query)
                for query in table_queries
            )
        )
        known: set[int] = set()
        for chunk in results:
            known.update(chunk)

        LOGGER.info(
            "Всего закэшировано %s уникальных объявлений из %s таблиц",
            len(known),
            len(table_queries),
        )
        print(
            f"[DB] Кэш готов: всего {len(known)} уникальных объявлений",
            flush=True,
        )
        return ExistingItemsCache(known)
    finally:
        await pool.close()


async def _load_table_ids(
    pool: asyncpg.Pool,
    semaphore: asyncio.Semaphore,
    query: TableQuery,
) -> set[int]:
    full_name = query.name
    column = query.column
    print(f"[DB] {full_name}: получаем статистику", flush=True)
    async with pool.acquire() as conn:
        stats = await conn.fetchrow(
            f"SELECT COUNT(*) AS total FROM {full_name}"
        )
    total = int(stats["total"] or 0)
    print(f"[DB] {full_name}: найдено {total} записей", flush=True)
    if total == 0:
        return set()

    parts = min(
        MAX_DB_CONCURRENCY,
        max(1, math.ceil(total / TARGET_ROWS_PER_CHUNK)),
    )
    chunk_size = max(1, math.ceil(total / parts))
    print(
        f"[DB] {full_name}: разбиваем на {parts} частей, размер блока ≈ {chunk_size}",
        flush=True,
    )

    async def fetch_chunk(index: int) -> set[int]:
        offset = index * chunk_size
        limit = min(chunk_size, total - offset)
        if limit <= 0:
            return set()
        async with semaphore:
            async with pool.acquire() as conn:
                print(
                    f"[DB] {full_name}: запрос части {index + 1}/{parts} "
                    f"(offset={offset}, limit={limit})",
                    flush=True,
                )
                rows = await conn.fetch(
                    f"SELECT {column} FROM {full_name} "
                    f"ORDER BY {column} OFFSET $1 LIMIT $2",
                    offset,
                    limit,
                )
        collected: set[int] = set()
        for row in rows:
            value = row[column]
            if value is None:
                continue
            try:
                collected.add(int(value))
            except (TypeError, ValueError):
                LOGGER.warning("Пропущено некорректное значение id=%r из %s", value, full_name)
        print(
            f"[DB] {full_name}: часть {index + 1}/{parts} завершена, "
            f"получено {len(collected)} записей",
            flush=True,
        )
        return collected

    tasks = [asyncio.create_task(fetch_chunk(i)) for i in range(parts)]
    result_chunks = await asyncio.gather(*tasks)
    collected_ids: set[int] = set()
    for portion in result_chunks:
        collected_ids.update(portion)
    print(
        f"[DB] {full_name}: всего собрано {len(collected_ids)} записей",
        flush=True,
    )
    return collected_ids
