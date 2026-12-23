# PolyCoder

一个多模型、多 Agent 的智能编程助手。**自实现 Agentic Loop**（不依赖 claude-agent-sdk 黑箱），
通过一行 `.env` 配置即可在 Anthropic / OpenAI / Gemini / Ollama / DeepSeek / Azure 之间切换后端；
内置 Coordinator（规划-分发-聚合）多 Agent 编排架构，配套本地 RAG 知识库（双路召回 + Cross-Encoder 重排）、
Skills 系统、会话持久化、会话指标收集、飞书机器人与完整可观测性栈。

> 设计文档见 `../docs/PolyCoder/Multi-Agent项目复现完整指南(v2-完整版).md`；
> RAG 重排改造与第 15 章自动化测试的专项文档亦在同目录。

---

## 核心特性

| 能力 | 说明 |
|------|------|
| **多 Provider 统一接入** | 改一行 `LLM_PROVIDER` 即可切换 Anthropic / OpenAI-compat（含 Ollama、DeepSeek、vLLM、Azure）/ Gemini，无需改代码、无 Node.js 依赖；视觉调用可独立指定 Provider/模型 |
| **自实现 Agentic Loop** | `while` 主循环状态机，工具调用检测 → 并行执行 → 结果回填，每一轮状态可读可调试 |
| **Coordinator 编排** | 主 Agent 只负责规划任务 DAG、分发给专家子 Agent、聚合结果（`/ask`、CLI 均走此架构） |
| **专家子 Agent** | code_writer / code_reviewer / debugger / test_writer / knowledge_agent，各自带独立 system prompt 与工具集 |
| **本地 RAG 知识库** | BM25（稀疏）+ 向量（bge-small-zh-v1.5 + Qdrant）双路召回 + RRF 融合 + Cross-Encoder（bge-reranker）重排；支持 txt/md/pdf/图片多模态解析，无关查询真拒答 |
| **知识库热更新与上传** | `POST /kb/reload` 免重启重建索引，`POST /kb/upload` 网页上传入库，飞书 file/image 消息自动入库 |
| **Skills 系统** | 8 个技能的索引常驻 system prompt，LLM 用 `get_skill_guide` 按需加载全文；编写 Agent 评测时可加载 `agent-eval-authoring` |
| **会话持久化** | JSONL 落盘 + Redis 缓存最近历史，支持多轮记忆与断点续传 |
| **会话指标收集** | `core/metrics.py` 逐轮/逐工具埋点，汇总延迟、Token、Prompt Cache 命中率、按多 Provider 价目估算费用 |
| **工作目录沙箱** | 所有工具与子 Agent 的文件操作限定在 `WORKSPACE` 内，禁止 `../` / 绝对路径穿越 |
| **可观测性** | 结构化日志（structlog）+ Prometheus 指标 + OpenTelemetry 链路追踪，Grafana 一处看齐 |
| **飞书机器人** | WebSocket 长连接接入飞书，群聊/私聊直接对话，文件/图片消息自动入知识库 |
| **容器化部署** | docker-compose 一键拉起 Agent + Redis + Qdrant + Prometheus + Grafana + Tempo + Loki + Promtail |

---

## 架构总览

```
                         ┌─────────────── FastAPI (main.py) ───────────────┐
                         │  POST /ask         GET /ask/stream (SSE)         │
                         │  POST /kb/reload   POST /kb/upload               │
                         └───────────────────────┬─────────────────────────┘
                                                 │
                          ┌──────────────────────▼──────────────────────┐
                          │           Coordinator 架构                   │
                          │       规划(DAG) → 分发 → 聚合                 │
                          │       (coordinator/agent.py)                 │
                          └──────────────────────┬──────────────────────┘
                                                 │ 按任务依赖（depends_on）分发
              ┌──────────────┬──────────────┬──────────────┬──────────────┐
              ▼              ▼              ▼              ▼              ▼
        code_writer    code_reviewer     debugger      test_writer   knowledge_agent
              └──────────────┴──────────────┴──────────────┴──────────────┘
                                    │ 每个子 Agent 内部驱动：
                          ┌─────────▼──────────┐  agent_core/loop.py
                          │  Agentic Loop        │  工具并行执行 + 上下文压缩
                          └─────────┬──────────┘
                                    │
       ┌────────────────────────────┼────────────────────────────┐
       │                            │                            │
┌──────▼───────┐   ┌───────────────▼──────────┐    ┌─────────────▼───────────┐
│ Provider 层   │   │  工具层 (tools/)          │    │  Skills (skills/)        │
│ (providers/)  │   │  读写/搜索/执行/RAG       │    │  get_skill_guide 按需加载│
│ 统一抽象       │   │  文档多模态加载           │    │                          │
└──────────────┘   └──────────────────────────┘    └──────────────────────────┘
```

### 模块速览

| 目录 | 职责 |
|------|------|
| `core/` | 全局配置（`config.py`）、工作目录沙箱（`workspace.py`）、会话指标（`metrics.py`）、知识库入库（`kb_ingest.py`） |
| `providers/` | Provider 统一抽象层与路由（Anthropic / OpenAI / Gemini + `router.py`，含视觉专用 Provider 路由） |
| `agent_core/` | Agentic Loop 状态机（`loop.py` / `state.py` / `executor.py` / `context.py`） |
| `coordinator/` | Coordinator 架构：`planner.py`（规划）+ `dispatcher.py`（分发）+ `agent.py`（编排） |
| `sub_agents/` | 专家子 Agent（code_writer / code_reviewer / debugger / test_writer / knowledge_agent） |
| `tools/` | 内置工具（`builtin/`）与文档加载器（`document_loaders/`，pdf/图片/文本切分） |
| `skills/` | Skills 系统：`loader.py` + `skill_tool.py` + 各 `*.md` 技能文档 |
| `knowledge_base/` | RAG 检索的知识库源文档目录（api_spec.md / coding_style.md 等，支持上传入库） |
| `persistence/` | 会话持久化：`session_store.py`（JSONL）+ `redis_client.py` |
| `observability/` | 日志 / 指标 / 链路追踪（`logging.py` / `metrics.py` / `tracing.py`） |
| `feishu/` | 飞书 WebSocket 机器人接入（含文件/图片消息自动入库） |
| `tests/` | 四层自动化测试（metrics / rag / tool_accuracy / e2e） |

---

## 快速开始

### 环境要求

- Python **3.14+**（本项目用 `uv` 管理，见 `pyproject.toml`）
- Redis 7+（可选，会话持久化用，未启动有降级处理）
- Qdrant（可选，RAG 向量存储用；本地跑 Docker 一键起，测试走 `:memory:` 免依赖）
- Docker 24+（仅容器化部署用）

### 本地运行

```bash
# 1. 安装依赖
uv sync

# 2. 配置 .env，至少填一个 Provider 的 Key
cp .env.docker .env   # 参考模板，按需修改

# 3. 启动服务（默认端口 8002）
uv run uvicorn main:app --host 0.0.0.0 --port 8002 --reload
#   或 python main.py
```

启动后：

- API 文档：<http://localhost:8002/docs>
- 前端测试页：<http://localhost:8002/>
- 健康检查：<http://localhost:8002/health>

### 命令行交互

```bash
uv run python cli.py
#   /usage 查看累计 Token 用量与估算费用，Ctrl+C 退出
#   每次运行结束自动打印会话指标报告（轮次 / 延迟 / Token / 费用 / 工具调用）
```

---

## 配置说明（`.env`）

```dotenv
# 选择 Provider（任选其一激活）
LLM_PROVIDER=anthropic          # anthropic | openai | gemini | ollama | deepseek | azure

# Anthropic（也兼容 Anthropic 协议的第三方网关，如 DeepSeek 的 anthropic 端点）
ANTHROPIC_API_KEY=sk-ant-...
ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic   # 可选，走第三方网关时填
LLM_MODEL=claude-sonnet-4-6

# OpenAI 兼容（Ollama / DeepSeek / vLLM / Azure）
OPENAI_API_KEY=sk-...
OPENAI_BASE_URL=https://api.openai.com/v1   # Ollama: http://localhost:11434/v1
OPENAI_MODEL=gpt-4o

# Gemini
GEMINI_API_KEY=AIza...
GEMINI_MODEL=gemini-2.0-flash

# 视觉专用 Provider（可选，留空则回退到对话 Provider）
# VISION_PROVIDER 填服务商类型（openai/anthropic/gemini），模型名放 VISION_MODEL
VISION_PROVIDER=
VISION_MODEL=
# 当模型名不在视觉能力启发式列表里、但实际支持视觉时显式声明
VISION_CAPABLE=false

# 重排（Cross-Encoder 精排）模型与未命中阈值（0~1 相关性分数）
RERANK_MODEL=BAAI/bge-reranker-base
RERANK_MIN_SCORE=0.3

# Coordinator 局部重规划（16.1，默认关闭；次数上限按一次用户请求计算）
ALLOW_REPLAN=false
MAX_REPLANS=1

# 工作目录沙箱：所有工具/子 Agent 的文件操作限定在此目录内
WORKSPACE=./workspace

# Redis（可选）
REDIS_HOST=localhost
REDIS_PORT=6379

# Qdrant（RAG 知识库向量库）：本地跑用 localhost；docker-compose 部署要改成服务名
QDRANT_URL=http://localhost:6333

# 可观测性：OTLP 导出地址（Tempo/Jaeger），不填则不导出
OTEL_EXPORTER_OTLP_ENDPOINT=

# 飞书机器人（可选，两者都填才启动）
FEISHU_APP_ID=
FEISHU_APP_SECRET=

APP_PORT=8002
```

### DAG 局部重规划（16.1）

设置 `ALLOW_REPLAN=true` 并重启服务，或在 Python 中使用 `CoordinatorAgent(allow_replan=True)`。
每波任务结束后，调度器用规则检查 `[MISSING_CONTEXT]` 和依赖阻断，只有命中才再次调用规划模型。
例如审查任务漏掉了对知识库任务的依赖，调度器会复用已查到的规范，只修正审查和受影响的下游。
正常的 `NEEDS_FIX`、检索未命中和网络超时不触发重规划。

`MAX_REPLANS` 默认 `1`，设为 `0` 即关闭。空计划、非法补丁和规划调用异常也消耗一次机会。
成功时日志记录 `dispatch_replanned`；补丁无效或次数用尽时报告未完成的任务，其余分支继续执行。
重规划用量计入请求总量，SSE 不会提前推送待替换的缺上下文答复。
可用 `uv run pytest tests/test_replan.py -q` 离线验证，无需真实模型或 API Key。

---

## API 接口

| 方法 & 路径 | 架构 | 说明 |
|-------------|------|------|
| `POST /ask` | Coordinator | 完整响应，支持 `session_id` 多轮记忆 |
| `GET /ask/stream` | Coordinator | SSE 流式，按子任务完成顺序推送 |
| `POST /session/clear` | — | 清除指定会话历史（JSONL + Redis） |
| `POST /kb/reload` | — | 重建知识库索引（热更新，不重启服务） |
| `POST /kb/upload` | — | 上传文档入库（multipart/form-data，支持多选，入库后自动重建） |
| `GET /health` | — | 健康检查 |
| `GET /metrics` | — | Prometheus 指标端点 |
| `GET /` | — | 前端测试页 |

**示例：**

```bash
# 完整响应
curl -X POST http://localhost:8002/ask \
  -H 'Content-Type: application/json' \
  -d '{"question": "写一个快速排序函数", "session_id": "demo"}'

# 流式响应
curl -N "http://localhost:8002/ask/stream?question=请写一首短诗"

# 知识库热更新（增删改 knowledge_base/ 目录后调用）
curl -X POST http://localhost:8002/kb/reload

# 上传文档入库
curl -X POST http://localhost:8002/kb/upload \
  -F "files=@./api_spec.md" -F "files=@./guide.pdf"
```

---

## RAG 知识库

`tools/builtin/knowledge_base.py` 实现三层漏斗检索（两阶段检索标准架构）：

1. **双路召回**（各取 top 30）：
   - **稠密召回**：`sentence-transformers` 加载 `BAAI/bge-small-zh-v1.5`（512 维、中文强、CPU 可跑、离线免费），存入 Qdrant（cosine / HNSW）；
   - **稀疏召回**：`rank-bm25` 进程内现建 BM25 索引，擅长精确术语 / 型号 / 错误码。
2. **RRF 融合**（取 top 20）：按名次做 Reciprocal Rank Fusion（k=60），双路共识优先，天然消除 cosine 与 BM25 量纲不可比的问题。
3. **Cross-Encoder 重排**：`BAAI/bge-reranker-base` 对候选 query-文档联合编码，sigmoid 后输出 0~1 相关性分数——精度最高但无法预计算，只精排少量候选。`rerank_score` 是最终排序依据与**未命中判定**：全部候选低于 `RERANK_MIN_SCORE` 则返回 `found=false`，无关查询真拒答（终结 RRF 名次分做不了绝对判断的问题）。

**多模态解析**：txt/md 语义切分；pdf 用 docling 解析文本/表格/图片（表格转 Markdown，图片并发调用视觉 LLM 描述）；图片直接调用视觉 LLM 描述。

**数据流入**：把文档放进 `knowledge_base/` 目录，或走 `POST /kb/upload` / 飞书文件消息入库；改动后 `POST /kb/reload` 热更新即可生效（Docker 部署下该目录已挂载到主机）。

---

## 容器化部署

```bash
# 编辑 .env.docker 配置 Provider / 视觉 / 飞书 / Redis
docker compose up -d --build
```

一键拉起以下服务：

| 服务 | 端口 | 用途 |
|------|------|------|
| agent | 8002 | 主服务 |
| redis | 6379 | 会话持久化 |
| qdrant | 6333 / 6334 | RAG 知识库向量存储 |
| prometheus | 9090 | 指标采集 |
| grafana | 3000 | 可视化（默认 admin/admin，指标+链路+日志一处看齐） |
| tempo | 4317 / 3200 | 链路追踪存储 |
| loki | 3100 | 日志存储 |
| promtail | — | 日志采集 |

---

## 测试

```bash
uv run pytest          # asyncio_mode = auto，见 pyproject.toml
```

四层自动化测试（`tests/`）：

| 层 | 文件 | 说明 |
|----|------|------|
| 指标单元测试 | `test_metrics.py` | `SessionMetrics` 聚合属性计算逻辑（轮次/延迟/费用/缓存命中率），不调用 LLM |
| RAG 检索质量 | `test_rag.py` | 用 `tests/fixtures/knowledge_base/` 已知文档验证检索结果，embedding 本地跑、向量库走 `:memory:`，不依赖 Docker、不调用对话 LLM |
| 工具准确率 | `test_tool_accuracy.py` | 验证 Agent 对"需查知识库"的问题确实调用 `search_knowledge_base`，需调用 LLM |
| 端到端集成 | `test_agent_e2e.py` | 用户提问 → Agentic Loop → 工具调用 → 回答 + 指标收集全流程，需调用 LLM |

> 前两层离线可跑；后两层调用真实 LLM，需在 `.env` 配置有效 API Key。

### MAST 失败分类（15.13）

`CoordinatorAgent.run()` 返回的 `result.metrics.failure_counts` 按事件计数。CLI 在有分类时打印汇总，
`to_dict()` 始终包含 `failure_counts`，结构化日志用 `failure_category` 标记对应事件。

- `spec_flaw`：前置依赖缺失、阻断或子 Agent 明确返回 `[MISSING_CONTEXT]`。跳过任务不增加 LLM 轮次。
- `misalignment`：模型在下一轮重试同一工具并成功，只标记原失败调用，不自动重试。
- `verification_failure`：最终答复按知识库 Skill 的格式引用了低于 `RERANK_MIN_SCORE` 的来源。正常检索已过滤这类结果，未命中或未采纳不计。

无法判定的记录保留 `None`。运行 `uv run pytest tests/test_metrics.py tests/test_failure_classification.py`
可使用模拟模型和检索结果验证分类，无需 API Key。

---

## 技术栈

FastAPI · Pydantic · structlog · OpenTelemetry · Prometheus · Redis · Qdrant ·
sentence-transformers（bge-small-zh-v1.5 / bge-reranker-base）· rank-bm25 ·
docling · PyMuPDF · lark-oapi · tenacity
