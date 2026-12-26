# sub_agents/knowledge_agent.py
"""
知识库检索子 Agent（14.11：RAG 作为一个 Skill 接入 Coordinator）。

定位：编码任务的"领域知识供给方"——查出内部 API 规范、编码规范、错误码
等信息，作为前置任务的产出，供后续 code_writer / code_reviewer 当上下文使用。
检索策略不写死在 system_prompt，而是放在 skills/knowledge-base-rag.md 里，
由 LLM 在循环中用 get_skill_guide 按需加载（和团队规范 Skill 同一套机制）。
"""
import json
from collections.abc import Iterator

from core.config import settings
from core.metrics import FailureCategory, classify_failure
from guardrails.injection import unwrap_untrusted
from providers.types import Message, ToolResultBlock, ToolUseBlock
from .base import SubAgent


def _search_hits(messages: tuple[Message, ...]) -> Iterator[dict]:
    """按调用 ID 匹配知识库返回，排除其他工具的输出和检索未命中。"""
    kb_calls: set[str] = set()
    for message in messages:
        for block in message.content:
            if isinstance(block, ToolUseBlock) and block.name == "search_knowledge_base":
                kb_calls.add(block.id)
            if not isinstance(block, ToolResultBlock) or block.is_error or block.tool_use_id not in kb_calls:
                continue
            try:
                data = json.loads(unwrap_untrusted(block.content))
            except ValueError:
                continue
            if not isinstance(data, dict) or data.get("found") is not True:
                continue
            hits = data.get("results")
            if isinstance(hits, list):
                yield from (hit for hit in hits if isinstance(hit, dict))


class KnowledgeAgent(SubAgent):

    def __init__(self, kb_dir: str = "knowledge_base",
                 qdrant_url: str | None = None):
        from tools.builtin.knowledge_base import KnowledgeBaseTool, get_kb_tool

        # kb_dir / qdrant_url 可注入，方便测试时换成 tests/fixtures 下的测试知识库、
        # 或走 ":memory:" 免 Docker（15.10/15.11）。
        # 默认读 settings.qdrant_url（.env / .env.docker 里配的），本地是 localhost、
        # Docker 部署是服务名 qdrant——和 tools/registry.py 注册工具时的口径一致。
        self._kb_dir = kb_dir
        # ⚠️ 关键：工具实例只建一次并缓存 + 默认配置下与 registry 共享全局单例。
        # 如果把 tools 写成每次访问都 new 一个 KnowledgeBaseTool，
        # SubAgent.run() 的工具循环里会多次读 .tools，于是反复新建工具、
        # 重连 Qdrant、从头 _load_all()+_build_index()（重编码全部 chunk、recreate 清库），
        # 懒加载缓存完全失效。放到 __init__ 里建一次即可。
        # 再者，registry.py 注册的实例和这里的实例必须是同一个（get_kb_tool()），
        # 否则 POST /kb/reload 热更新只能刷新其中一个，另一个还用旧索引检索。
        # 只有注入了自定义 kb_dir / qdrant_url（测试、demo）时才单独 new。
        if kb_dir == "knowledge_base" and qdrant_url is None:
            self._kb_tool = get_kb_tool()
        else:
            self._kb_tool = KnowledgeBaseTool(
                kb_dir=kb_dir,
                qdrant_url=qdrant_url or settings.qdrant_url,
            )

    @property
    def name(self) -> str:
        return "knowledge_agent"

    @property
    def system_prompt(self) -> str:
        # 瘦身：不再把检索策略写死在这里，改为引导 LLM 先加载 knowledge-base-rag 技能，
        # 按其中的决策树操作。检索规范的"单一事实来源"是那份 SKILL.md，不是这段 prompt。
        return (
            "你是团队内部技术知识库检索专家，服务于编码类子任务——"
            "为 code_writer / code_reviewer / debugger 供给团队的内部 API 规范、"
            "编码规范、错误码约定、架构约定。\n"
            "当需要检索知识库时，**先调用 get_skill_guide('knowledge-base-rag') 获取检索操作指南**，"
            "再严格按指南里的决策树驱动 search_knowledge_base 工具（评估→改写→重试→带来源归因）。"
            "绝不凭空编造 API 或规范；知识库里没有的，如实说明。"
        )

    @property
    def tools(self):
        # 只需挂 search_knowledge_base；get_skill_guide 由 SubAgent.run() 恒定注入（见 9.5）。
        # 返回 __init__ 里缓存的同一个实例，不要在这里 new（否则索引每次重建）。
        return [self._kb_tool]

    def classify_answer(self, text: str, messages: tuple[Message, ...]) -> FailureCategory | None:
        """只检查最终答复按 knowledge-base-rag 约定引用的来源，不把召回或拒答当成采纳。"""
        if "（来自 " not in text:
            return None
        answer = text.replace("`", "")
        scores: dict[tuple[str, str], float] = {}
        for hit in _search_hits(messages):
            source, path, score = hit.get("source"), hit.get("title_path"), hit.get("rerank_score")
            if not isinstance(source, str) or not isinstance(path, str) or not source or not path:
                continue
            if type(score) not in (int, float) or not 0 <= score <= 1:
                continue
            if f"（来自 {source} 的《{path}》）" in answer or f"（来自 {source} 的 {path}）" in answer:
                # 改写查询后同一来源可能已得到更强的证据。
                key = source, path
                scores[key] = max(scores.get(key, 0.0), score)

        # 正常检索已过滤阈值以下的片段；仅当低分片段真正被引用时才报警。
        adopted_low = any(s < settings.rerank_min_score for s in scores.values())
        return classify_failure(adopted_low_relevance=adopted_low)
