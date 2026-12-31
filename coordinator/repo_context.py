# coordinator/repo_context.py
"""
只读仓库探索与预算化上下文构建（18.2.1）。

在规划或单执行者修改前，先在获准工作区内完成只读定位：
  1. 读取项目约定与依赖配置（pyproject.toml / pytest.ini / Makefile / README.md），提取候选测试命令及来源；
  2. 扫描源码建立 Python 定义、导入与调用图（排除缓存、构建产物、虚拟环境与受保护独立验收目录）；
  3. 按用户需求追踪「定义 → 调用方 → 关联测试」，记录文件路径、行段、SHA256 版本与相关原因；
  4. 生成受预算约束的 RepoContext，不做任何写盘操作。
"""
from __future__ import annotations

import ast
import hashlib
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

EXCLUDED_DIRS = frozenset({
    ".git", "__pycache__", "node_modules", ".venv", "venv",
    ".desktop-build", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "dist", "build", "target", ".tox",
})

# 常见中英文领域同义词线索，帮助无文件名需求（如“列表和导出接口的分页上限”）连接代码符号与文档字符串
_DOMAIN_SYNONYMS: dict[str, tuple[str, ...]] = {
    "分页": ("page", "pager", "paginate", "pagination", "limit", "offset", "page_size"),
    "上限": ("max", "cap", "limit", "upper", "bound"),
    "列表": ("list", "listing", "items", "rows"),
    "导出": ("export", "exporter", "exporting", "dump", "csv"),
    "优惠券": ("coupon", "discount", "voucher"),
    "折扣": ("discount", "coupon", "payable"),
    "应付": ("payable", "total", "subtotal", "amount", "price", "pricing"),
    "账单": ("invoice", "billing", "bill"),
    "结算": ("invoice", "billing", "settle"),
    "登录": ("login", "auth", "authenticate", "token", "session"),
}

IntentKind = Literal["qa", "review", "modify", "ambiguous"]


def classify_task_intent(question: str) -> IntentKind:
    text = (question or "").strip()
    if not text:
        return "ambiguous"
    has_modify = bool(re.search(
        r"(修复|修改|重构|实现|新增|删除|补(?:充)?(?:回归)?测试|改为|调到|封顶|\bfix\b|\bmodify\b|\bimplement\b|\brefactor\b)",
        text,
        re.IGNORECASE,
    ))
    has_review = bool(re.search(r"(审查|review|代码检查|挑毛病|检查漏洞)", text, re.IGNORECASE))
    has_qa = bool(re.search(r"(解释|说明|介绍|什么是|为什么|原理|区别)", text, re.IGNORECASE))
    if has_modify:
        return "modify"
    if has_review:
        return "review"
    if has_qa:
        return "qa"
    return "ambiguous"


@dataclass
class RepoFileHit:
    path: str
    start_line: int
    end_line: int
    version: str
    reason: str
    role: Literal["implementation", "caller", "test", "config"]
    snippet: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class CandidateCommand:
    command: str
    source: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class RepoContext:
    base_commit: str
    intent: IntentKind
    hits: list[RepoFileHit] = field(default_factory=list)
    candidate_commands: list[CandidateCommand] = field(default_factory=list)
    conventions: list[str] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    budget_chars: int = 12_000

    def to_dict(self) -> dict:
        return {
            "base_commit": self.base_commit,
            "intent": self.intent,
            "hits": [h.to_dict() for h in self.hits],
            "candidate_commands": [c.to_dict() for c in self.candidate_commands],
            "conventions": list(self.conventions),
            "open_questions": list(self.open_questions),
            "budget_chars": self.budget_chars,
        }

    def to_prompt_block(self) -> str:
        lines = [
            f"【只读仓库探索上下文 RepoContext】（base_commit={self.base_commit or 'HEAD'}，意图={self.intent}）"
        ]
        if self.conventions:
            lines.append("项目约定：" + "；".join(self.conventions))
        if self.candidate_commands:
            cmds = "；".join(f"`{c.command}`（来源：{c.source}）" for c in self.candidate_commands)
            lines.append(f"候选测试命令（仅供参考，最终以预设验证清单为准）：{cmds}")
        if self.open_questions:
            lines.append("待确认事项：" + "；".join(self.open_questions))
        lines.append("相关文件定位（定义 → 调用方 → 测试）：")
        used = sum(len(x) + 1 for x in lines)
        for hit in self.hits:
            header = (
                f"- `{hit.path}`（第 {hit.start_line}–{hit.end_line} 行，角色={hit.role}，"
                f"version={hit.version[:16]}…）：{hit.reason}"
            )
            block = header
            if hit.snippet:
                rem = self.budget_chars - used - len(header) - 20
                if rem > 80:
                    snip = hit.snippet[:rem]
                    block = f"{header}\n```python\n{snip}\n```"
            if used + len(block) > self.budget_chars and len(lines) > 4:
                break
            lines.append(block)
            used += len(block) + 1
        return "\n".join(lines)


@dataclass
class _PyModuleInfo:
    rel_path: str
    module_name: str
    is_test: bool
    total_lines: int
    version: str
    text: str
    defined_symbols: dict[str, tuple[int, int]]
    imported_modules: set[str]
    imported_symbols: set[str]
    called_names: set[str]
    docstring_and_comments: str


def _is_test_path(rel_posix: str) -> bool:
    parts = Path(rel_posix).parts
    name = Path(rel_posix).name
    return (
        "tests" in parts
        or name.startswith("test_")
        or name.endswith("_test.py")
    )


def _extract_query_terms(query: str) -> tuple[set[str], set[str]]:
    """返回 (英文/数字标识符集合, 中文关键词集合)。"""
    en_terms = {t.lower() for t in re.findall(r"[a-zA-Z_][a-zA-Z0-9_]{1,}|[0-9]{2,}", query)}
    zh_hits: set[str] = set()
    for zh_word, expansions in _DOMAIN_SYNONYMS.items():
        if zh_word in query:
            zh_hits.add(zh_word)
            en_terms.update(expansions)
    # 补充 2~4 字中文词组片段用于匹配源码注释/文档字符串
    for seg in re.findall(r"[\u4e00-\u9fff]{2,6}", query):
        for size in (2, 3):
            for i in range(0, len(seg) - size + 1):
                token = seg[i : i + size]
                if token not in {"现在", "可能", "拿到", "保留", "正常", "请修", "请求", "接口", "都应", "应当"}:
                    zh_hits.add(token)
    return en_terms, zh_hits


def _discover_configs(root: Path) -> tuple[list[CandidateCommand], list[str]]:
    commands: list[CandidateCommand] = []
    conventions: list[str] = []

    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        text = pyproject.read_text(encoding="utf-8", errors="ignore")
        if "[tool.pytest" in text or "pytest" in text:
            commands.append(CandidateCommand("pytest -q", "pyproject.toml"))
        if "pythonpath" in text:
            conventions.append("pyproject.toml 配置了 pytest pythonpath")
        if "requires-python" in text:
            m = re.search(r'requires-python\s*=\s*"([^"]+)"', text)
            if m:
                conventions.append(f"Python 版本要求 {m.group(1)}")

    pytest_ini = root / "pytest.ini"
    if pytest_ini.is_file():
        commands.append(CandidateCommand("pytest -q", "pytest.ini"))

    makefile = root / "Makefile"
    if makefile.is_file():
        mtext = makefile.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"^test\s*:", mtext, re.MULTILINE):
            commands.append(CandidateCommand("make test", "Makefile"))

    if not commands and (root / "tests").is_dir():
        commands.append(CandidateCommand("python -m pytest -q tests", "tests/ 目录约定"))

    return commands, conventions


def _parse_py_module(root: Path, file_path: Path) -> _PyModuleInfo | None:
    try:
        raw = file_path.read_bytes()
        if b"\x00" in raw:
            return None
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None

    rel_posix = file_path.relative_to(root).as_posix()
    mod_parts = list(Path(rel_posix).with_suffix("").parts)
    if mod_parts and mod_parts[-1] == "__init__":
        mod_parts = mod_parts[:-1]
    module_name = ".".join(mod_parts)

    lines = text.splitlines()
    total_lines = max(1, len(lines))
    ver = hashlib.sha256(raw).hexdigest()

    defined: dict[str, tuple[int, int]] = {}
    imp_mods: set[str] = set()
    imp_syms: set[str] = set()
    calls: set[str] = set()
    docs: list[str] = []

    for line in lines:
        if "#" in line:
            docs.append(line.split("#", 1)[1].strip())

    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _PyModuleInfo(
            rel_path=rel_posix,
            module_name=module_name,
            is_test=_is_test_path(rel_posix),
            total_lines=total_lines,
            version=ver,
            text=text,
            defined_symbols={},
            imported_modules=set(),
            imported_symbols=set(),
            called_names=set(),
            docstring_and_comments="\n".join(docs),
        )

    if mod_doc := ast.get_docstring(tree):
        docs.append(mod_doc)

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
            defined[node.name] = (node.lineno, end_ln)
            if d := ast.get_docstring(node):
                docs.append(d)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id.isupper():
                    end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
                    defined[target.id] = (node.lineno, end_ln)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imp_mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imp_mods.add(node.module)
                for alias in node.names:
                    imp_syms.add(alias.name)
                    imp_mods.add(f"{node.module}.{alias.name}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                calls.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                calls.add(node.func.attr)

    return _PyModuleInfo(
        rel_path=rel_posix,
        module_name=module_name,
        is_test=_is_test_path(rel_posix),
        total_lines=total_lines,
        version=ver,
        text=text,
        defined_symbols=defined,
        imported_modules=imp_mods,
        imported_symbols=imp_syms,
        called_names=calls,
        docstring_and_comments="\n".join(docs),
    )


def build_repo_context(
    workspace_root: str | Path,
    query: str,
    *,
    base_commit: str = "",
    excluded_paths: list[str] | None = None,
    budget_chars: int = 12_000,
    max_files: int = 12,
) -> RepoContext:
    """
    在只读模式下扫描 workspace_root，追踪「定义 → 调用方 → 关联测试」，构建 RepoContext。
    """
    root = Path(workspace_root).resolve()
    intent = classify_task_intent(query)
    open_questions: list[str] = []
    if intent == "ambiguous":
        open_questions.append("未明确是仅做代码解释/审查还是需要修改源码，请确认预期动作与准改目录")

    commands, conventions = _discover_configs(root)
    protected = tuple(p.rstrip("/") for p in (excluded_paths or []))

    modules: dict[str, _PyModuleInfo] = {}
    for path in sorted(root.rglob("*.py")):
        if not path.is_file() or path.is_symlink():
            continue
        rel_parts = path.relative_to(root).parts
        if any(p.startswith(".") or p in EXCLUDED_DIRS for p in rel_parts):
            continue
        rel_posix = path.relative_to(root).as_posix()
        if any(rel_posix == p or rel_posix.startswith(p + "/") for p in protected):
            continue
        info = _parse_py_module(root, path)
        if info is not None and (info.defined_symbols or info.text.strip()):
            modules[rel_posix] = info

    en_terms, zh_terms = _extract_query_terms(query)

    # 1. 对非测试实现文件打分，找出核心定义模块与符号
    impl_scores: list[tuple[int, str, list[str]]] = []
    core_modules: set[str] = set()
    core_symbols: set[str] = set()

    for rel_path, info in modules.items():
        if info.is_test:
            continue
        score = 0
        reasons: list[str] = []
        matched_defs: list[str] = []
        low_path = rel_path.lower()

        for term in en_terms:
            if len(term) >= 3 and term in low_path:
                score += 4
        for sym in info.defined_symbols:
            sym_low = sym.lower()
            if any(t in sym_low or sym_low in t for t in en_terms if len(t) >= 3):
                score += 6
                matched_defs.append(sym)
        matched_zh = [zw for zw in zh_terms if zw in info.docstring_and_comments or zw in info.text]
        if matched_zh:
            score += 3 * len(matched_zh[:3])
            reasons.append(f"命中领域说明（{'/'.join(matched_zh[:3])}）")
        if matched_defs:
            reasons.insert(0, f"定义核心符号 {', '.join(matched_defs[:4])}")
        elif score > 0:
            all_defs = list(info.defined_symbols)[:3]
            if all_defs:
                reasons.append(f"包含符号 {', '.join(all_defs)}")

        if score > 0:
            impl_scores.append((score, rel_path, reasons))

    impl_scores.sort(key=lambda item: (-item[0], item[1]))
    hits: list[RepoFileHit] = []
    chosen_paths: set[str] = set()

    # 选出核心定义模块（若某文件被其他非测试模块导入，优先标为 implementation，导入它的标为 caller）
    imported_by_others: set[str] = set()
    for info in modules.values():
        if not info.is_test:
            imported_by_others.update(info.imported_modules)

    for score, rel_path, reasons in impl_scores:
        info = modules[rel_path]
        is_leaf_caller = (
            bool(info.imported_modules)
            and info.module_name not in imported_by_others
            and any(
                other.module_name in info.imported_modules
                for _, p2, _ in impl_scores
                if p2 != rel_path and (other := modules[p2])
            )
        )
        role: Literal["implementation", "caller"] = "caller" if is_leaf_caller else "implementation"
        if role == "implementation":
            core_modules.add(info.module_name)
            core_symbols.update(info.defined_symbols.keys())
        lines = info.text.splitlines()
        end_ln = min(len(lines), 60)
        reason_str = "；".join(reasons) if reasons else "与需求关键词相关"
        if role == "caller":
            reason_str = f"调用方入口：{reason_str}"
        hits.append(RepoFileHit(
            path=rel_path,
            start_line=1,
            end_line=max(1, end_ln),
            version=info.version,
            reason=reason_str,
            role=role,
            snippet="\n".join(lines[:end_ln]),
        ))
        chosen_paths.add(rel_path)
        if len(hits) >= max_files // 2 + 2:
            break

    # 若还没有 core_modules，退回用已命中的全部非测试模块追踪下游调用方与测试
    if not core_modules:
        for h in hits:
            mod = modules[h.path]
            core_modules.add(mod.module_name)
            core_symbols.update(mod.defined_symbols.keys())

    # 2. 追踪尚未收录的调用方（导入或调用了核心定义模块/符号的非测试文件）
    for rel_path, info in modules.items():
        if info.is_test or rel_path in chosen_paths:
            continue
        mod_overlap = core_modules & info.imported_modules
        sym_overlap = core_symbols & (info.imported_symbols | info.called_names)
        if mod_overlap or sym_overlap:
            target_desc = ", ".join(sorted(sym_overlap or mod_overlap)[:3])
            lines = info.text.splitlines()
            end_ln = min(len(lines), 60)
            hits.append(RepoFileHit(
                path=rel_path,
                start_line=1,
                end_line=max(1, end_ln),
                version=info.version,
                reason=f"调用方：导入/调用 {target_desc}",
                role="caller",
                snippet="\n".join(lines[:end_ln]),
            ))
            chosen_paths.add(rel_path)
            core_modules.add(info.module_name)
            core_symbols.update(info.defined_symbols.keys())

    # 3. 追踪关联测试文件（导入或调用了实现/调用方模块的测试）
    tracked_modules = {modules[p].module_name for p in chosen_paths if p in modules and modules[p].module_name}
    tracked_symbols: set[str] = set()
    for p in chosen_paths:
        if p in modules:
            tracked_symbols.update(modules[p].defined_symbols.keys())

    for rel_path, info in modules.items():
        if not info.is_test or rel_path in chosen_paths:
            continue
        mod_overlap = tracked_modules & info.imported_modules
        sym_overlap = tracked_symbols & (info.imported_symbols | info.called_names)
        if mod_overlap or sym_overlap or any(t in rel_path.lower() for t in en_terms if len(t) >= 4):
            ref_desc = ", ".join(sorted(sym_overlap or mod_overlap)[:3]) or "相关业务模块"
            lines = info.text.splitlines()
            end_ln = min(len(lines), 60)
            hits.append(RepoFileHit(
                path=rel_path,
                start_line=1,
                end_line=max(1, end_ln),
                version=info.version,
                reason=f"关联测试：验证 {ref_desc}",
                role="test",
                snippet="\n".join(lines[:end_ln]),
            ))
            chosen_paths.add(rel_path)
            if len(hits) >= max_files:
                break

    return RepoContext(
        base_commit=base_commit,
        intent=intent,
        hits=hits[:max_files],
        candidate_commands=commands,
        conventions=conventions,
        open_questions=open_questions,
        budget_chars=budget_chars,
    )
