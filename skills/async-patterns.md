---
name: async-patterns
description: 本项目的 asyncio 规范——后台任务、锁与并发约束、已踩过的坑。审查或编写涉及 async/await/asyncio、并发协程、Lock/Event/Condition 的代码时加载。
---

## 本项目的异步架构

```
main.py (FastAPI + uvicorn 事件循环)
  ├── lifespan()
  │     ├── asyncio.create_task(_warmup_kb())        ← 后台一次性任务（知识库预热）
  │     └── asyncio.create_task(ws_manager.start())  ← 飞书 WebSocket 长连接常驻
  └── HTTP 处理函数（与 Agent 共用同一事件循环）
```

## 后台常驻任务模板

```python
# 通用循环型后台任务（启动：create_task；关闭：cancel + gather）
async def background_loop():
    while True:
        try:
            await do_work()
        except Exception as e:
            print(f"[Loop] 错误：{e}")
        await asyncio.sleep(interval)

# 启动
_task = asyncio.create_task(background_loop())
# 关闭（lifespan 收尾时）
_task.cancel()
await asyncio.gather(_task, return_exceptions=True)
```

## 并发的关键约束

（以下模式源自早期 Swarm 白板的并发实践——Swarm 已于 2026-09 移除，但这些
asyncio 约束是通用的，审查任何并发代码时都适用。）

1. **"读 + 写"必须在 Lock 内完成原子化**：从"检查状态"到"修改状态"若不在
   同一把锁内，两个协程会同时通过检查、各自修改——经典 check-then-act 竞态。

2. **通知等待者用 Condition，不用 Event**：
   ```python
   # ✗ 有竞态（本项目踩过的坑）
   self._event.set()
   self._event.clear()   # 如果等待者在 set 和 clear 之间还没醒来，通知丢失

   # ✓ 正确做法
   async with self._condition:
       self._condition.notify_all()
   ```

3. **不要在 Lock 内做 I/O**：
   ```python
   # ✗ 持锁时间过长
   async with self._lock:
       data = await redis.get(...)    # 网络 I/O 阻塞其他协程获取锁

   # ✓ 先读再锁
   data = await redis.get(...)
   async with self._lock:
       self._tasks[tid] = Task(**data)
   ```

4. **CPU 密集操作放线程池**（本项目知识库的实践）：
   ```python
   # ✗ embedding 是 CPU 密集的同步调用，直接 await 会卡住整个事件循环
   vectors = model.encode(texts)

   # ✓ 放线程池，事件循环继续服务其他请求
   vectors = await asyncio.to_thread(model.encode, texts)
   ```

## asyncio.sleep vs time.sleep

- `await asyncio.sleep(5)` → 让出控制权，其他协程可以运行
- `time.sleep(5)` → 阻塞整个事件循环，所有协程都卡住 5 秒

本项目全部使用 `asyncio.sleep`，任何出现 `time.sleep` 的代码都是 Bug。
