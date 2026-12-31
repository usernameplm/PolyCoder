# core/config.py
# 统一读取所有配置——整个项目只从这里拿配置，修改 .env 立刻生效。

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    # LLM Provider 选择
    llm_provider: str = "anthropic"

    # Anthropic
    anthropic_api_key: str = ""
    anthropic_base_url: str = ""

    # OpenAI / 兼容服务
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o"

    # Gemini
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.0-flash"

    # Redis
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_url: str = ""

    # Qdrant（RAG 知识库向量库）：本地跑用 localhost，docker-compose 部署要改成服务名
    # http://qdrant:6333（同一 Docker 网络内用服务名互相访问，不能用 localhost）
    qdrant_url: str = "http://localhost:6333"

    # 飞书机器人（第 12 章）
    feishu_app_id: str = ""
    feishu_app_secret: str = ""

    # 通用
    llm_model: str = "claude-sonnet-4-6"
    app_port: int = 8002

    # 工作目录：所有工具（读/写/搜索/执行）和子 Agent 的文件操作都限定在此目录内，
    # 且禁止路径穿越到目录外。启动时用环境变量 WORKSPACE 覆盖，默认当前目录。
    workspace: str = "."

    # 可观测性：OpenTelemetry 链路追踪导出地址（Jaeger/Tempo 等），不填则不导出
    otel_exporter_otlp_endpoint: str = ""

    # 18.1.5 API 访问控制与 CORS 收敛
    require_auth: bool = False
    api_token: str = ""
    allowed_origins: str = "http://localhost:3000,http://localhost:8002,http://127.0.0.1:8002,http://127.0.0.1:1420"

    # 18.2.10 请求级执行预算（0 表示不启用全局硬上限；仓库任务单独传入 TaskCard/Budget）
    request_max_tokens: int = Field(default=0, ge=0)
    request_max_tasks: int = Field(default=0, ge=0)

    # 视觉调用专用的 Provider/模型（可选）。
    # 留空时回退到对话用的 llm_provider/对应模型，见 providers/router.py 的 get_vision_provider()。
    vision_provider: str = ""
    vision_model: str = ""
    # 当模型名不在 OpenAIProvider 的启发式列表里，但实际支持视觉时，用这个显式声明。
    vision_capable: bool = False

    # 重排（Cross-Encoder 精排）：RRF 融合后对 top 候选逐对打分的模型与未命中阈值。
    # rerank_min_score 是 sigmoid 后的 0~1 相关性分数，低于此值的候选判为不相关；
    # 全部候选低于阈值时 search_knowledge_base 返回 found=false（无关查询真拒答）。
    # 阈值初值 0.3，需按知识库实际数据校准（见《RAG重排改造实施计划》第五节）。
    rerank_model: str = "BAAI/bge-reranker-base"
    rerank_min_score: float = 0.3

    # 依赖上下文压缩（14.15）：预算按下游任务计算，核心结论和代码块允许超出预算。
    context_compaction_enabled: bool = False
    context_budget_chars: int = 12000
    context_min_chars_per_dep: int = 1500
    context_compaction_use_relevance: bool = True

    # 16.1 局部重规划：默认关闭，次数上限按请求而非按任务计算。
    allow_replan: bool = False
    max_replans: int = Field(default=1, ge=0)

    guardrail_tool_policy: bool = True
    guardrail_injection_scan: bool = True
    guardrail_output_redact: bool = True

    # ── 对话与运行轨迹持久化（第 20 章，MySQL 8.4）──────────────────────
    persist_enabled: bool = True
    persist_sqlite_path: str = ""             # 可选：离线单测或轻量本地 SQLite 路径
    mysql_host: str = "127.0.0.1"             # Compose 内覆盖为服务名 mysql
    mysql_port: int = 3306
    mysql_user: str = "polycoder"
    mysql_password: str = ""                  # 在 .env / .env.mysql 中填强密码
    mysql_database: str = "polycoder"
    persist_db_pool_size: int = 10
    persist_db_wait_seconds: float = 60
    persist_history_turns: int = 10
    persist_history_mode: str = "final_text"  # final_text | with_trace_summary
    persist_history_max_chars: int = 4000
    persist_max_field_chars: int = 20000
    persist_retention_days: int = 30
    persist_stale_run_seconds: float = 0

    # ── 流式续播与多实例共享运行态（20.19）────────────────────────────
    instance_id: str = "default"
    run_replay_enabled: bool = True
    run_replay_mode: str = "local"            # local | redis
    run_replay_redis_url: str = ""            # 留空时回退到 redis_url 或 redis://host:port
    run_event_flush_interval_ms: int = 50
    run_event_flush_batch_size: int = 32
    run_checkpoint_interval_ms: int = 1000
    run_heartbeat_interval_seconds: float = 5.0
    run_lock_ttl_seconds: float = 30.0
    run_lock_renew_interval_seconds: float = 10.0
    run_watchdog_interval_seconds: float = 10.0
    run_heartbeat_timeout_seconds: float = 35.0
    run_stream_maxlen: int = 2000
    run_stream_ttl_seconds: int = 3600
    run_terminal_meta_ttl_seconds: int = 600

# 全局单例——所有模块都 from core.config import settings 来使用
settings = Settings()