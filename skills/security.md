---
name: security
description: 本项目安全规范——路径遍历防护、输入校验、沙箱写入与工作区边界。审查涉及文件操作、用户/LLM 输入、路径拼接、注入风险的代码时加载。
---

## 路径遍历防护（已实现）

本项目通过 `core/workspace.py` 的 `resolve_safe_path()` 与 `write_text_sandboxed()` 防止路径逃出授权工作目录：

```python
def resolve_safe_path(raw_path: str, workspace: Path | None = None) -> Path:
    workspace = (workspace or get_workspace()).resolve()
    target = (workspace / raw_path).resolve()
    if target != workspace and workspace not in target.parents:
        raise PathTraversalError(f"路径 '{raw_path}' 解析后跑出了工作目录范围，拒绝访问")
    return target
```

**关键点**：必须用 `Path.parents` / `Path.is_relative_to()` 做层级判断，不能只用字符串 `startswith`（避免 `/ws-evil` 命中 `/ws` 前缀）。

## 服务端输入校验（`core/validation.py`）

| 入口 | 校验函数 | 规则 |
|------|----------|------|
| 会话标识 `session_id` | `validate_session_id(session_id)` | 仅允许 `[a-zA-Z0-9_\-.]{1,128}`，拒绝控制字符与穿越片段 |
| 工作区内相对路径 | `validate_relative_path(path)` | 拒绝空路径、绝对路径、反斜杠、`..` 与控制字符 |
| 知识库上传文件名 | `validate_upload_name(name)` | 拒绝路径分隔符、控制字符、`.` / `..` 与超长名称 |

## 写入与仓库隔离场景

| 场景 | 正确做法 | 错误做法 |
|------|----------|----------|
| 普通工作区写入 | `write_text_sandboxed(raw_path, content, workspace=...)` | `open(path, 'w').write(code)` |
| 仓库任务局部编辑 | 在独立 Git worktree 内调用 `apply_edit(path, expected_version, old_text, new_text)` | 直接覆盖原始仓库工作区 |
| 任何用户/LLM 提供的路径 | 先过 `validate_relative_path()` 与 `resolve_safe_path()` | 直接字符串拼接使用 |

## 禁止事项

- 禁止 `os.system()`、`subprocess.run(shell=True)` + 不可信输入
- 禁止 `eval()`、`exec()` 执行 LLM 输出
- 禁止把密钥硬编码进代码或 Git 历史（写入前由 `guardrails/tool_policy.py` 扫描高风险密钥）
