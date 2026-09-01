---
name: api-design
description: 本项目 FastAPI 端点设计规范——路由、状态码、响应模型。审查或编写 REST 接口、HTTP 端点、路由时加载。
---

## 已有端点参考（main.py）

| 方法 | 路由 | 用途 |
|------|------|------|
| POST | `/ask` | 通用对话入口（Coordinator 架构，完整响应） |
| GET | `/ask/stream` | SSE 流式对话（按子任务完成顺序推送） |
| POST | `/session/clear` | 清除会话历史（JSONL + Redis） |
| POST | `/kb/reload` | 重建知识库索引（热更新） |
| POST | `/kb/upload` | 上传文档入知识库（multipart，自动重建索引） |
| GET | `/health` | 健康检查 |
| GET | `/metrics` | Prometheus 指标 |

（早期版本曾有 `/swarm/*` 系列端点，已随 Swarm 模块于 2026-09 移除，见设计文档第 7 章声明。）

## 路由命名规则

- 资源名词复数：`/sessions`、`/tasks`
- 层级嵌套表示从属：`/kb/tasks/{id}/apply` 这类"资源下的子操作"
- 操作用 HTTP 方法，不用动词路由（`/getTask` ✗）

## 状态码使用（本项目已有的模式）

```python
# 404 - 资源不存在
if not session:
    raise HTTPException(status_code=404, detail=f"会话 {session_id} 不存在")

# 400 - 请求参数问题（含工具层校验拒收）
raise HTTPException(status_code=400, detail="不支持的文件类型...")

# 500 - 内部错误（如知识库重建失败）
raise HTTPException(status_code=500, detail=f"知识库重建失败：{e}")
```

## 响应模型（Pydantic）

每个端点必须有明确的 Response 模型：

```python
class AskResponse(BaseModel):
    text: str = Field(default="", description="Agent 的回答")
    session_id: str = Field(default="", description="本次请求使用的会话 ID")
    usage: dict = Field(default_factory=dict, description="Token 用量")
    error: str | None = Field(default=None, description="错误信息")
```

禁止直接返回 `dict`——Pydantic 模型提供自动校验和 OpenAPI 文档。

## 新增端点的清单

1. 在 `main.py` 定义 Request/Response 模型
2. 实现端点函数
3. 在 `static/index.html` 加对应的前端调用
4. 手动用 curl 或浏览器测试一遍
