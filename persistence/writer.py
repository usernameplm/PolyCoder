# persistence/writer.py
"""
异步批量写入队列（20.7）。
"""
import asyncio

from observability.logging import logger


class PersistenceWriter:

    def __init__(self, db, *, batch_size: int = 100, flush_interval: float = 0.2, max_queue: int = 10_000):
        self.db = db
        self.batch_size = batch_size
        self.flush_interval = flush_interval
        self._queue: asyncio.Queue[tuple[str, tuple]] = asyncio.Queue(maxsize=max_queue)
        self._task: asyncio.Task | None = None
        self.dropped = 0

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="persistence-writer")

    def enqueue(self, sql: str, params: tuple = ()) -> None:
        try:
            self._queue.put_nowait((sql, params))
        except asyncio.QueueFull:
            self.dropped += 1
            if self.dropped % 100 == 1:
                logger.warning("persistence_queue_full", dropped=self.dropped, qsize=self._queue.qsize())

    async def flush(self) -> None:
        if self._task is None or self._task.done():
            await self._drain_inline()
            return
        await self._queue.join()

    async def stop(self) -> None:
        await self.flush()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            first = await self._queue.get()
            batch = [first]
            deadline = loop.time() + self.flush_interval
            while len(batch) < self.batch_size:
                timeout = deadline - loop.time()
                if timeout <= 0:
                    break
                try:
                    batch.append(await asyncio.wait_for(self._queue.get(), timeout))
                except asyncio.TimeoutError:
                    break
            await self._write_batch(batch)
            for _ in batch:
                self._queue.task_done()

    async def _drain_inline(self) -> None:
        batch = []
        while not self._queue.empty():
            batch.append(self._queue.get_nowait())
        if batch:
            await self._write_batch(batch)
            for _ in batch:
                self._queue.task_done()

    async def _write_batch(self, batch: list[tuple[str, tuple]]) -> None:
        try:
            async with self.db.transaction() as conn:
                for sql, params in batch:
                    await conn.execute(sql, params)
        except Exception as e:
            logger.error("persistence_batch_failed", size=len(batch), error=str(e))
            for sql, params in batch:
                try:
                    async with self.db.transaction() as conn:
                        await conn.execute(sql, params)
                except Exception as e2:
                    logger.error("persistence_write_failed", sql=sql.strip()[:80], error=str(e2))
