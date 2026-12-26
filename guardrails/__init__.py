from core.config import settings
from observability.logging import logger
from observability.metrics import guardrail_events_total

from .injection import UNTRUSTED_DATA_PROMPT, scan_injection, wrap_untrusted
from .redaction import redact_secrets
from .tool_policy import PolicyDecision, check_tool_call

UNTRUSTED_SOURCE_TOOLS = frozenset({"read_file", "search_code", "search_knowledge_base", "list_dir"})


class Guardrails:
    def check_tool_call(self, agent_name: str | None, tool_name: str, tool_input: dict) -> PolicyDecision:
        if not settings.guardrail_tool_policy:
            return PolicyDecision(True)
        decision = check_tool_call(agent_name, tool_name, tool_input)
        if not decision.allowed:
            guardrail_events_total.labels(kind="tool_denied", agent=agent_name or "-").inc()
            logger.warning(
                "guardrail_tool_denied", agent=agent_name, tool=tool_name, reason=decision.reason
            )
        elif decision.reason == "policy_missing":
            logger.warning("guardrail_policy_missing", agent=agent_name, tool=tool_name)
        return decision

    def filter_tool_result(self, agent_name: str | None, tool_name: str, content: str) -> str:
        if not settings.guardrail_injection_scan or tool_name not in UNTRUSTED_SOURCE_TOOLS:
            return content
        hits = scan_injection(content)
        if hits:
            guardrail_events_total.labels(kind="injection_flagged", agent=agent_name or "-").inc()
            logger.warning("guardrail_injection_flagged", agent=agent_name, tool=tool_name, rules=hits)
        return wrap_untrusted(tool_name, content, hits)

    def scan_user_input(self, text: str, session_id: str | None = None) -> list[str]:
        if not settings.guardrail_injection_scan:
            return []
        hits = scan_injection(text)
        if hits:
            logger.info("guardrail_user_input_suspicious", session_id=session_id, rules=hits)
        return hits

    def filter_output(self, text: str, source: str = "coordinator") -> str:
        if not settings.guardrail_output_redact or not text:
            return text
        redacted, count = redact_secrets(text)
        if count:
            guardrail_events_total.labels(kind="secret_redacted", agent=source).inc(count)
            logger.warning("guardrail_secret_redacted", source=source, count=count)
        return redacted


_guardrails = Guardrails()


def get_guardrails() -> Guardrails:
    return _guardrails
