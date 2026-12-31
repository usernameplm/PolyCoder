# persistence/schema.py
"""
对话全链路持久化的表结构（第 20 章）。MySQL 8.4（InnoDB，utf8mb4）主方言，
同时提供等价的 SQLite 内存测试迁移定义供无 Docker 沙箱离线单测使用。

四张核心表：
  conversations  会话：一个 session_id 一行
  messages       消息：每轮 1 条 user + 1 条 assistant（assistant 先占位、后回填）
  agent_runs     运行：一次 /ask 背后整次执行的汇总
  run_steps      步骤：plan / sub_agent / llm_call / tool_call，parent_step_id 组成树
"""


def _id(n: int) -> str:
    return f"VARCHAR({n}) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"


_TABLE_OPTS = "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci"

MIGRATIONS: dict[int, list[str]] = {
    1: [
        f"""
        CREATE TABLE IF NOT EXISTS conversations (
            id                   {_id(128)} NOT NULL,
            user_id              VARCHAR(128) NOT NULL DEFAULT '',
            title                VARCHAR(255) NOT NULL DEFAULT '新对话',
            source               VARCHAR(64)  NOT NULL DEFAULT 'web',
            status               TINYINT      NOT NULL DEFAULT 1,
            message_count        INT          NOT NULL DEFAULT 0,
            total_input_tokens   BIGINT       NOT NULL DEFAULT 0,
            total_output_tokens  BIGINT       NOT NULL DEFAULT 0,
            last_message_id      BIGINT       NULL,
            created_at           DOUBLE       NOT NULL,
            updated_at           DOUBLE       NOT NULL,
            PRIMARY KEY (id),
            KEY idx_conv_user_status_updated (user_id, status, updated_at)
        ) {_TABLE_OPTS}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS messages (
            id                 BIGINT       NOT NULL AUTO_INCREMENT,
            conversation_id    {_id(128)} NOT NULL,
            parent_message_id  BIGINT       NULL,
            role               VARCHAR(16)  NOT NULL,
            content            LONGTEXT     NOT NULL DEFAULT (''),
            finish_reason      VARCHAR(32)  NOT NULL DEFAULT '',
            run_id             {_id(64)} NULL,
            input_tokens       INT          NOT NULL DEFAULT 0,
            output_tokens      INT          NOT NULL DEFAULT 0,
            latency_ms         BIGINT       NOT NULL DEFAULT 0,
            error_message      LONGTEXT     NULL,
            feedback           VARCHAR(16)  NOT NULL DEFAULT '',
            status             TINYINT      NOT NULL DEFAULT 1,
            created_at         DOUBLE       NOT NULL,
            updated_at         DOUBLE       NOT NULL,
            PRIMARY KEY (id),
            KEY idx_msg_conv_status_id (conversation_id, status, id),
            KEY idx_msg_run (run_id),
            CONSTRAINT fk_msg_conv FOREIGN KEY (conversation_id) REFERENCES conversations (id),
            CONSTRAINT chk_msg_role CHECK (role IN ('user', 'assistant'))
        ) {_TABLE_OPTS}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS agent_runs (
            run_id                {_id(64)} NOT NULL,
            conversation_id       {_id(128)} NOT NULL,
            user_message_id       BIGINT       NULL,
            assistant_message_id  BIGINT       NULL,
            user_message          TEXT         NOT NULL DEFAULT (''),
            entry                 VARCHAR(32)  NOT NULL DEFAULT 'ask',
            status                VARCHAR(32)  NOT NULL DEFAULT 'running',
            instance_id           VARCHAR(128) NOT NULL DEFAULT '',
            trace_id              VARCHAR(64)  NOT NULL DEFAULT '',
            plan_json             LONGTEXT     NULL,
            llm_calls             INT          NOT NULL DEFAULT 0,
            tool_calls            INT          NOT NULL DEFAULT 0,
            tool_errors           INT          NOT NULL DEFAULT 0,
            sub_agent_calls       INT          NOT NULL DEFAULT 0,
            input_tokens          BIGINT       NOT NULL DEFAULT 0,
            output_tokens         BIGINT       NOT NULL DEFAULT 0,
            error_message         TEXT         NULL,
            started_at            DOUBLE       NOT NULL,
            finished_at           DOUBLE       NULL,
            duration_ms           BIGINT       NOT NULL DEFAULT 0,
            PRIMARY KEY (run_id),
            KEY idx_runs_conv_started (conversation_id, started_at),
            KEY idx_runs_status_started (status, started_at),
            CONSTRAINT fk_runs_conv FOREIGN KEY (conversation_id) REFERENCES conversations (id)
        ) {_TABLE_OPTS}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS run_steps (
            id              BIGINT       NOT NULL AUTO_INCREMENT,
            run_id          {_id(64)} NOT NULL,
            step_id         {_id(64)} NOT NULL,
            parent_step_id  {_id(64)} NULL,
            seq             INT          NOT NULL,
            kind            VARCHAR(32)  NOT NULL,
            name            VARCHAR(255) NOT NULL DEFAULT '',
            agent_name      VARCHAR(255) NOT NULL DEFAULT '',
            task_id         VARCHAR(128) NOT NULL DEFAULT '',
            turn_index      INT          NULL,
            tool_use_id     VARCHAR(128) NOT NULL DEFAULT '',
            status          VARCHAR(32)  NOT NULL DEFAULT 'running',
            input_json      LONGTEXT     NULL,
            output_text     LONGTEXT     NULL,
            truncated       TINYINT      NOT NULL DEFAULT 0,
            input_tokens    INT          NOT NULL DEFAULT 0,
            output_tokens   INT          NOT NULL DEFAULT 0,
            stop_reason     VARCHAR(64)  NULL,
            error           TEXT         NULL,
            data_json       LONGTEXT     NULL,
            started_at      DOUBLE       NOT NULL,
            finished_at     DOUBLE       NULL,
            duration_ms     BIGINT       NOT NULL DEFAULT 0,
            PRIMARY KEY (id),
            UNIQUE KEY uq_steps_run_step (run_id, step_id),
            KEY idx_steps_run_seq (run_id, seq),
            KEY idx_steps_kind_name_started (kind, name, started_at),
            CONSTRAINT fk_steps_run FOREIGN KEY (run_id) REFERENCES agent_runs (run_id)
        ) {_TABLE_OPTS}
        """,
    ],
}

SQLITE_MIGRATIONS: dict[int, list[str]] = {
    1: [
        """
        CREATE TABLE IF NOT EXISTS conversations (
            id                   TEXT PRIMARY KEY,
            user_id              TEXT NOT NULL DEFAULT '',
            title                TEXT NOT NULL DEFAULT '新对话',
            source               TEXT NOT NULL DEFAULT 'web',
            status               INTEGER NOT NULL DEFAULT 1,
            message_count        INTEGER NOT NULL DEFAULT 0,
            total_input_tokens   INTEGER NOT NULL DEFAULT 0,
            total_output_tokens  INTEGER NOT NULL DEFAULT 0,
            last_message_id      INTEGER NULL,
            created_at           REAL NOT NULL,
            updated_at           REAL NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_conv_user_status_updated ON conversations (user_id, status, updated_at)",
        """
        CREATE TABLE IF NOT EXISTS messages (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id    TEXT NOT NULL REFERENCES conversations (id),
            parent_message_id  INTEGER NULL,
            role               TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
            content            TEXT NOT NULL DEFAULT '',
            finish_reason      TEXT NOT NULL DEFAULT '',
            run_id             TEXT NULL,
            input_tokens       INTEGER NOT NULL DEFAULT 0,
            output_tokens      INTEGER NOT NULL DEFAULT 0,
            latency_ms         INTEGER NOT NULL DEFAULT 0,
            error_message      TEXT NULL,
            feedback           TEXT NOT NULL DEFAULT '',
            status             INTEGER NOT NULL DEFAULT 1,
            created_at         REAL NOT NULL,
            updated_at         REAL NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_msg_conv_status_id ON messages (conversation_id, status, id)",
        "CREATE INDEX IF NOT EXISTS idx_msg_run ON messages (run_id)",
        """
        CREATE TABLE IF NOT EXISTS agent_runs (
            run_id                TEXT PRIMARY KEY,
            conversation_id       TEXT NOT NULL REFERENCES conversations (id),
            user_message_id       INTEGER NULL,
            assistant_message_id  INTEGER NULL,
            user_message          TEXT NOT NULL DEFAULT '',
            entry                 TEXT NOT NULL DEFAULT 'ask',
            status                TEXT NOT NULL DEFAULT 'running',
            instance_id           TEXT NOT NULL DEFAULT '',
            trace_id              TEXT NOT NULL DEFAULT '',
            plan_json             TEXT NULL,
            llm_calls             INTEGER NOT NULL DEFAULT 0,
            tool_calls            INTEGER NOT NULL DEFAULT 0,
            tool_errors           INTEGER NOT NULL DEFAULT 0,
            sub_agent_calls       INTEGER NOT NULL DEFAULT 0,
            input_tokens          INTEGER NOT NULL DEFAULT 0,
            output_tokens         INTEGER NOT NULL DEFAULT 0,
            error_message         TEXT NULL,
            started_at            REAL NOT NULL,
            finished_at           REAL NULL,
            duration_ms           INTEGER NOT NULL DEFAULT 0
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_runs_conv_started ON agent_runs (conversation_id, started_at)",
        "CREATE INDEX IF NOT EXISTS idx_runs_status_started ON agent_runs (status, started_at)",
        """
        CREATE TABLE IF NOT EXISTS run_steps (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id          TEXT NOT NULL REFERENCES agent_runs (run_id),
            step_id         TEXT NOT NULL,
            parent_step_id  TEXT NULL,
            seq             INTEGER NOT NULL,
            kind            TEXT NOT NULL,
            name            TEXT NOT NULL DEFAULT '',
            agent_name      TEXT NOT NULL DEFAULT '',
            task_id         TEXT NOT NULL DEFAULT '',
            turn_index      INTEGER NULL,
            tool_use_id     TEXT NOT NULL DEFAULT '',
            status          TEXT NOT NULL DEFAULT 'running',
            input_json      TEXT NULL,
            output_text     TEXT NULL,
            truncated       INTEGER NOT NULL DEFAULT 0,
            input_tokens    INTEGER NOT NULL DEFAULT 0,
            output_tokens   INTEGER NOT NULL DEFAULT 0,
            stop_reason     TEXT NULL,
            error           TEXT NULL,
            data_json       TEXT NULL,
            started_at      REAL NOT NULL,
            finished_at     REAL NULL,
            duration_ms     INTEGER NOT NULL DEFAULT 0,
            UNIQUE (run_id, step_id)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_steps_run_seq ON run_steps (run_id, seq)",
        "CREATE INDEX IF NOT EXISTS idx_steps_kind_name_started ON run_steps (kind, name, started_at)",
    ],
}
