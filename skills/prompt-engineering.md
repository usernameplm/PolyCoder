---
name: prompt-engineering
description: 本项目 Agent 提示词规范——结构模板和输出解析约定。修改子 Agent 的 system prompt、新增 Agent、设计结构化协议标记时加载。
---

## 本项目 system prompt 结构

每个子 Agent（`sub_agents/*.py`）的 system prompt 必须包含：

```
1. 角色定位（一句话说明职责边界）
2. 工作流程（编号步骤，只引用该角色真实已注册的工具）
3. 输出格式（精确模板，含协议标记）
4. 约束（禁止越权或编造已执行测试结论）
```

## 输出解析与协议标记约定

| 标记 | 用途 | 解析方 |
|------|------|--------|
| `[MISSING_CONTEXT]` | 回复开头声明缺少必需的上游任务产出 | `core/metrics.py` `is_missing_context()` 与 `coordinator/dispatcher.py` |
| `[核心结论]` / `[详细过程]` | 上游长产出分段标注，压缩时完整保留核心结论 | `coordinator/context_compactor.py` `split_sections()` |
| ` ```python ... ``` ` | 代码块展示与压缩保护 | `coordinator/context_compactor.py` |

## 关键原则

1. **工具列表与权限严格对齐**：提示词中提到的工具必须与子类的 `tools` 属性及 `guardrails/tool_policy.py` 的 `DEFAULT_POLICY` 一致（桌面 `DesktopRole` 只有 `code_writer` 拥有 `propose_file`）。
2. **用"必须"/"禁止"**，不用模糊措辞。
3. **模型自述不等于验证通过**：最终完成与测试通过由 `coordinator/results.py` 和独立验证器（`verification/verifier.py`）写入，模型不得自行宣告项目测试已通过。
