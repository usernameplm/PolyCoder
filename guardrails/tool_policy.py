from dataclasses import dataclass
from fnmatch import fnmatch

from .redaction import find_high_risk_secrets

ALWAYS_ALLOWED = frozenset({"get_skill_guide", "get_prior_output"})


@dataclass(frozen=True)
class AgentToolRule:
    tools: frozenset[str]
    write_patterns: tuple[str, ...] = ()


DEFAULT_POLICY: dict[str, AgentToolRule] = {
    "code_writer": AgentToolRule(frozenset({"read_file", "run_python", "write_file"})),
    "code_reviewer": AgentToolRule(frozenset({"read_file", "search_code"})),
    "debugger": AgentToolRule(frozenset({"read_file", "run_python", "search_code", "write_file"})),
    "test_writer": AgentToolRule(
        frozenset({"read_file", "run_python", "write_file"}),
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

    if tool_name == "write_file":
        secrets = find_high_risk_secrets(str(tool_input.get("content", "")))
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
