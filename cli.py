"""
cli.py — 命令行交互入口

功能：
- 循环读取用户输入
- 调用 CoordinatorAgent.run()（规划→分发→聚合，跟 /ask 一致）并打印回答
- /usage 命令查看累计 Token 用量
- Ctrl+C 退出
"""

import asyncio
from pc_monitor import meter
from coordinator.agent import CoordinatorAgent

_coordinator = CoordinatorAgent()


async def main():
    import os
    if endpoint := os.getenv("PC_OTLP_ENDPOINT"):
        from observability.tracing import setup_tracing
        setup_tracing("polycoder-cli", endpoint)
    print("=" * 50)
    print("  Agent 已就绪（Coordinator 架构：规划→分发→聚合）")
    print("  输入问题后按回车，输入 /usage 查看 Token 用量")
    print("  按 Ctrl+C 退出")
    print("=" * 50)

    total_input = 0   # 累计输入 Token
    total_output = 0  # 累计输出 Token

    while True:
        try:
            question = input("\n你：").strip()
        except (KeyboardInterrupt, EOFError):
            print("\n已退出。")
            break

        if not question:
            continue

        # 内置命令
        if question == "/usage":
            print(f"  累计 Token：输入 {total_input}，输出 {total_output}")
            print(f"  大约费用（Sonnet）：${(total_input * 3 + total_output * 15) / 1_000_000:.4f} USD")
            continue

        if question.lower() in ("quit", "q", "exit", "退出"):
            print("再见！")
            break

        # 调用 Agent
        try:
            print("Agent：", end="", flush=True)
            async with meter.observe("cli"):
                result = await _coordinator.run(question)
                if not result.text.strip() and getattr(result, "outcome", None) is None:
                    meter.partial()
            print(result.text)
            if (outcome := getattr(result, "outcome", None)) is not None and outcome.overall_status != "completed":
                reason = f"（{outcome.error.message}）" if outcome.error else ""
                print(f"  [状态] {outcome.overall_status} | 验证：{outcome.verification}{reason}")

            # 累计 Token 用量
            total_input  += result.input_tokens
            total_output += result.output_tokens
            print(f"  （本次：输入 {result.input_tokens} / 输出 {result.output_tokens} tokens）")

            # 会话指标报告（15.12）：轮次/延迟/Token/费用/工具调用一览
            if result.metrics:
                result.metrics.print_report()

        except Exception as e:
            print(f"\n[错误] {e}")
            print("提示：检查 .env 里的 ANTHROPIC_API_KEY 是否正确，以及网络是否正常。")


if __name__ == "__main__":
    asyncio.run(main())