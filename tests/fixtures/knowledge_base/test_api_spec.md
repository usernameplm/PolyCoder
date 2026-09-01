# PolyCoder 内部 API 规范

## 统一请求封装
所有对外请求必须通过 core.http.HttpClient，禁止直接使用 requests 或 httpx。
HttpClient 内置超时（默认 10 秒）、重试（指数退避，最多 3 次）和链路追踪 header。

## 统一响应结构
内部接口返回 JSON，固定结构为 code、message、data 三个字段。
code 等于 0 表示成功，data 是业务数据；code 非 0 表示失败，需抛出 ApiError。

## 分页约定
列表接口统一使用 page（从 1 开始）和 page_size（默认 20，最大 100）两个参数。
返回的 data 里包含 items 列表和 total 总数。
