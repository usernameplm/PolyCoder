import re

_HIGH_RISK: list[tuple[str, re.Pattern]] = [
    (
        "private_key",
        re.compile(
            r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY(?: BLOCK)?-----"
            r"[\s\S]+?-----END (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY(?: BLOCK)?-----"
        ),
    ),
    # Anthropic 必须先于通用 sk- 规则，避免误分类。
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]{24,}=*", re.I)),
]

_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|secret(?:[_-]?key)?|password|passwd|access[_-]?token|token)\b"
    r"(\s*[:=]\s*)(['\"])([^'\"\s]{8,})\3"
)
_PLACEHOLDER = re.compile(
    r"(?i)your|example|xxx|placeholder|changeme|dummy|test|fake|sample|\*\*\*|<|\$\{|\.\.\."
)


def find_high_risk_secrets(text: str) -> list[str]:
    return [name for name, pattern in _HIGH_RISK if pattern.search(text)]


def redact_secrets(text: str) -> tuple[str, int]:
    count = 0
    for name, pattern in _HIGH_RISK:
        text, replacements = pattern.subn(f"[REDACTED:{name}]", text)
        count += replacements

    def mask(match: re.Match) -> str:
        nonlocal count
        value = match.group(4)
        if _PLACEHOLDER.search(value) or value.startswith("[REDACTED"):
            return match.group(0)
        count += 1
        return f"{match.group(1)}{match.group(2)}{match.group(3)}[REDACTED]{match.group(3)}"

    return _ASSIGNMENT.sub(mask, text), count
