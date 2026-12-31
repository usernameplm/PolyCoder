from contextvars import ContextVar
from dataclasses import dataclass
from fnmatch import fnmatch

from .redaction import find_high_risk_secrets

ALWAYS_ALLOWED = frozenset({"get_skill_guide", "get_prior_output"})
REPO_EDIT_TOOLS = frozenset({"apply_edit", "create_file", "delete_file"})
repo_workspace_active: ContextVar[bool] = ContextVar("repo_workspace_active", default=False)


@dataclass(frozen=True)
class AgentToolRule:
    tools: frozenset[str]
    write_patterns: tuple[str, ...] = ()


DEFAULT_POLICY: dict[str, AgentToolRule] = {
    "code_writer": AgentToolRule(
        frozenset({"read_file", "list_dir", "search_code", "run_python", "write_file"})
    ),
    "code_reviewer": AgentToolRule(
        frozenset({"read_file", "list_dir", "search_code"})
    ),
    "debugger": AgentToolRule(
        frozenset({"read_file", "list_dir", "search_code", "run_python", "write_file"})
    ),
    "test_writer": AgentToolRule(
        frozenset({"read_file", "list_dir", "search_code", "run_python", "write_file"}),
        write_patterns=("tests/*", "test_*.py", "*/test_*.py", "*_test.py", "*/*_test.py"),
    ),
    "knowledge_agent": AgentToolRule(frozenset({"search_knowledge_base"})),
}


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    reason: str = ""


def check_tool_call(
    agent_name: str | None,
    tool_name: str,
    tool_input: dict,
    policy: dict[str, AgentToolRule] | None = None,
) -> PolicyDecision:
    policy = DEFAULT_POLICY if policy is None else policy

    if tool_name in {"write_file", "create_file", "apply_edit"}:
        body_key = "new_text" if tool_name == "apply_edit" else "content"
        secrets = find_high_risk_secrets(str(tool_input.get(body_key, "")))
        if secrets:
            return PolicyDecision(
                False,
                f"写入内容中含疑似密钥（{', '.join(secrets)}），请改为从环境变量读取，不要把密钥写进代码文件",
            )

    if agent_name is None or tool_name in ALWAYS_ALLOWED:
        return PolicyDecision(True)

    # Desktop 的候选文件不直接写盘，只在已有桌面作用域内授予此专用能力。
    if agent_name == "code_writer" and tool_name == "propose_file":
        from coordinator.dispatcher import desktop_scope

        if desktop_scope.get() is not None:
            return PolicyDecision(True)

    rule = policy.get(agent_name)
    if rule is None:
        return PolicyDecision(True, "policy_missing")

    # 独立 Git worktree 仓库任务（18.3）允许有写权限的角色调用版本化局部编辑工具。
    if tool_name in REPO_EDIT_TOOLS and repo_workspace_active.get() and "write_file" in rule.tools:
        if rule.write_patterns:
            path = str(tool_input.get("path", "")).replace("\\", "/").lstrip("./")
            if not any(fnmatch(path, pattern) for pattern in rule.write_patterns):
                return PolicyDecision(
                    False,
                    f"子 Agent '{agent_name}' 只能编辑 {list(rule.write_patterns)}，拒绝编辑 '{path}'",
                )
        return PolicyDecision(True)

    if tool_name not in rule.tools:
        return PolicyDecision(
            False,
            f"子 Agent '{agent_name}' 无权调用工具 '{tool_name}'，允许的工具：{sorted(rule.tools | ALWAYS_ALLOWED)}",
        )
    if tool_name == "write_file" and rule.write_patterns:
        path = str(tool_input.get("path", "")).replace("\\", "/").lstrip("./")
        if not any(fnmatch(path, pattern) for pattern in rule.write_patterns):
            return PolicyDecision(
                False,
                f"子 Agent '{agent_name}' 只能写入 {list(rule.write_patterns)}，拒绝写入 '{path}'",
            )
    return PolicyDecision(True)
