# PolyCoder 编码规范

## 命名与类型
函数和变量用 snake_case，类用 PascalCase，常量用 UPPER_SNAKE_CASE。
所有公开函数必须写完整的类型注解，优先使用 list、dict 等内置泛型。

## 异步规范
IO 操作一律使用 async await，禁止在协程里做阻塞调用。
并发多个协程用 asyncio.gather，不要创建不受管理的裸 Task。

## 错误码约定
参数校验失败返回错误码 1001，未认证返回 1002，资源不存在返回 2001，
服务内部错误返回 5001，上游服务超时返回 5002。
