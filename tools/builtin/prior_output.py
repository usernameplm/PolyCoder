"""分页读取当前任务被压缩的前置产出；实例只注册在本次 SubAgent.run 中。"""
from tools.base import BaseTool
from pc_monitor import probes

_MAX_LIMIT = 8000


class GetPriorOutputTool(BaseTool):
    def __init__(self, outputs: dict[str, str]):
        self._outputs = dict(outputs)

    @property
    def name(self) -> str:
        return "get_prior_output"

    @property
    def description(self) -> str:
        return (
            "分页读取前置任务的原文。仅在参考信息中出现省略提示、且确实需要被省略的内容时使用。"
            f"可读取的任务：{', '.join(self._outputs)}。"
        )

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "enum": list(self._outputs),
                    "description": "省略提示中的前置任务 ID",
                },
                "offset": {"type": "integer", "description": "原文起始字符偏移，默认 0"},
                "limit": {"type": "integer", "description": f"读取字符数，默认 4000，上限 {_MAX_LIMIT}"},
            },
            "required": ["task_id"],
        }

    async def execute(self, inputs: dict) -> str:
        task_id = inputs.get("task_id")
        if not isinstance(task_id, str) or task_id not in self._outputs:
            return probes.tool_error(f"错误：没有任务 '{task_id}' 的产出。可读取的任务：{list(self._outputs)}", "invalid")

        text = self._outputs[task_id]
        try:
            offset = min(len(text), max(0, int(inputs.get("offset", 0))))
            limit = min(_MAX_LIMIT, max(1, int(inputs.get("limit", 4000))))
        except (TypeError, ValueError, OverflowError):
            return probes.tool_error("错误：offset 和 limit 必须是整数。", "invalid")

        end = min(offset + limit, len(text))
        if end < len(text):
            status = f"共 {len(text)} 字；继续读取请把 offset 设为 {end}"
        else:
            status = "已到结尾"
        return f"{text[offset:end]}\n\n（已显示第 {offset}–{end} 字，{status}）"
