import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from desktop_api.monitor import queries

DS = {"type": "prometheus", "uid": "prometheus"}
JOB = 'job="polycoder"'
SCOPE = JOB + ',channel=~"${channel:regex}"'
CHANNELS = ["web", "api", "desktop", "cli", "feishu"]
shared = queries("1h", "all")


def same(key):
    return shared[key].replace(JOB, SCOPE).replace("[1h]", "[$__range]")


def agg(metric, by="", labels="", *, instant=False, scoped=True):
    selector = (SCOPE if scoped else JOB) + ("," + labels if labels else "")
    func, window = ("increase", "$__range") if instant else ("rate", "$__rate_interval")
    op = "sum" + (f" by ({by})" if by else "")
    return f"{op}({func}({metric}{{{selector}}}[{window}]))"


def quantile(metric, q, by="", labels="", *, scoped=True):
    groups = "le" + ("," + by if by else "")
    return f"histogram_quantile({q}, {agg(metric + '_bucket', groups, labels, scoped=scoped)})"


def mean(metric, by="", labels=""):
    return agg(metric + "_sum", by, labels) + " / (" + agg(metric + "_count", by, labels) + " > 0)"


def fraction(numerator, denominator):
    return f"({numerator}) / (({denominator}) > 0)"


def stat(title, expr, unit="short"):
    return ("stat", title, expr, unit, "")


def line(title, expr, legend="", unit="short"):
    return ("timeseries", title, expr, unit, legend)


def count(name, labels=""):
    return agg(name, labels=labels, instant=True)


def boards():
    req, stage = "pc_requests_total", "pc_stage_events_total"
    elapsed = "pc_stage_seconds"
    return [
        ("pc-overview", "系统运行总览", [
            stat("已结束请求", count(req)),
            stat("完整交付率", fraction(count(req, 'outcome="ok"'), count(req)), "percentunit"),
            stat("活跃执行数", same("active")),
            stat("平均耗时", same("average"), "s"),
            stat("P95", same("p95"), "s"),
            stat("P99", same("p95").replace("0.95,", "0.99,"), "s"),
            line("每分钟完成量", "60 * " + agg(req, "outcome"), "{{outcome}}"),
            line("耗时 P95 趋势", quantile("pc_request_seconds", .95), "P95", "s"),
        ]),
        ("pc-channels", "多渠道请求分析", [
            line("请求 / 分钟", "60 * " + agg(req, "channel"), "{{channel}}"),
            line("入口与终态 / 秒", agg(req, "channel,outcome"), "{{channel}} · {{outcome}}"),
            line("首个 SSE 结果 P95", quantile(elapsed, .95, "channel", 'stage="first"'), "{{channel}}", "s"),
            line("端到端 P95", quantile("pc_request_seconds", .95, "channel"), "{{channel}}", "s"),
            line("活跃执行", f"sum by (channel) (pc_active{{{SCOPE}}})", "{{channel}}"),
            line("过期租约 / 秒", agg("pc_lease_expired_total", "channel"), "{{channel}}"),
            line("丢弃步骤 / 秒", agg("pc_points_dropped_total", "channel"), "{{channel}}"),
            line("完整交付率", fraction(agg(req, "channel", 'outcome="ok"'), agg(req, "channel")),
                 "{{channel}}", "percentunit"),
        ]),
        ("pc-models", "LLM 模型性能与成本", [
            stat("估算费用（非账单）", count("pc_cost_usd_total"), "currencyUSD"),
            stat("依赖压缩节省字符", count("pc_compaction_saved_chars_total")),
            line("模型调用 / 秒", agg("pc_model_calls_total", "model"), "{{model}}"),
            line("估算美元 / 分钟", "60 * " + agg("pc_cost_usd_total", "model"), "{{model}}"),
            line("Token / 秒（缓存不再相加）", agg("pc_tokens_total", "model,kind"), "{{model}} · {{kind}}"),
            line("缓存读 / 报告输入", fraction(agg("pc_tokens_total", "model", 'kind="cache_read"'),
                 agg("pc_tokens_total", "model", 'kind="input"')), "{{model}}", "percentunit"),
            line("单轮推理 P95", quantile(elapsed, .95, "channel", 'stage="llm"'), "{{channel}}", "s"),
            line("模型异常与截断 / 秒", agg(stage, "outcome", 'stage="llm",outcome!="ok"'), "{{outcome}}"),
        ]),
        ("pc-dag", "多 Agent 编排与调度", [
            line("规划结果 / 秒", agg(stage, "stage,outcome", 'stage=~"plan|replan"'), "{{stage}} · {{outcome}}"),
            line("规划 P95", quantile(elapsed, .95, "stage", 'stage=~"plan|replan"'), "{{stage}}", "s"),
            line("平均任务数", mean("pc_plan_tasks", "phase"), "{{phase}}"),
            line("平均派发宽度", mean("pc_wave_width"), "每波任务数"),
            line("每请求专家并发峰值 P95", quantile("pc_worker_peak", .95), "并发峰值"),
            line("派发前等待 P95", quantile("pc_worker_wait_seconds", .95, "agent"), "{{agent}}", "s"),
            line("波次 / 秒", agg(stage, "channel", 'stage="wave"'), "{{channel}}"),
            line("依赖阻断 / 秒", agg(stage, "outcome", 'stage="dependency"'), "{{outcome}}"),
            line("专家尝试 / 秒", agg("pc_workers_total", "agent,outcome"), "{{agent}} · {{outcome}}"),
            line("专家平均耗时", fraction(agg("pc_worker_seconds_total", "agent"),
                 agg("pc_workers_total", "agent")), "{{agent}}", "s"),
        ]),
        ("pc-tools", "Agentic Loop 与工具", [
            line("平均轮数", mean("pc_loop_turns", "agent"), "{{agent}}"),
            line("Loop 退出 / 秒", agg(stage, "outcome", 'stage="loop"'), "{{outcome}}"),
            line("工具调用 / 秒", agg("pc_tool_calls_total", "tool,outcome"), "{{tool}} · {{outcome}}"),
            line("工具 P95", quantile("pc_tool_seconds", .95, "tool"), "{{tool}}", "s"),
            line("工具成功率", fraction(agg("pc_tool_calls_total", "tool", 'outcome="ok"'),
                 agg("pc_tool_calls_total", "tool")), "{{tool}}", "percentunit"),
            line("参数错误或超时 / 秒", agg("pc_tool_calls_total", "tool,outcome",
                 'outcome=~"invalid|timeout"'), "{{tool}} · {{outcome}}"),
            line("重试恢复 / 秒", agg("pc_tool_recovered_total", "tool"), "{{tool}}"),
        ]),
        ("pc-rag", "RAG 知识库检索", [
            stat("有效检索命中率", fraction(count(stage, 'stage="rag",outcome="hit"'),
                 count(stage, 'stage="rag",outcome=~"hit|miss"')), "percentunit"),
            stat("检索未命中率", fraction(count(stage, 'stage="rag",outcome="miss"'),
                 count(stage, 'stage="rag",outcome=~"hit|miss"')), "percentunit"),
            line("检索结果 / 秒", agg(stage, "outcome", 'stage="rag"'), "{{outcome}}"),
            line("各阶段 P95", quantile(elapsed, .95, "stage", 'stage=~"rag|embed|vector|bm25|rerank"'), "{{stage}}", "s"),
            line("过滤前最高分 P50", quantile("pc_rag_top_score", .5), "rerank_score"),
            line("最高分累积分桶 / 秒", agg("pc_rag_top_score_bucket", "le"), "≤ {{le}}"),
            line("索引与加载 P95（服务级）", quantile("pc_maintenance_seconds", .95, "stage,source",
                 scoped=False), "{{source}} · {{stage}}", "s"),
            line("文档解析结果 / 秒（服务级）", agg("pc_maintenance_events_total", "kind,outcome",
                 'stage="document"', scoped=False), "{{kind}} · {{outcome}}"),
        ]),
        ("pc-recovery", "失败分类与重规划", [
            line("MAST 事件 / 分钟", "60 * " + agg("pc_failures_total", "category"), "{{category}}"),
            line("各专家的失败事件 / 秒", agg("pc_failures_total", "agent,category"), "{{agent}} · {{category}}"),
            stat("补规划尝试", count("pc_replans_total", 'stage="attempt"')),
            stat("补丁合并率", fraction(count("pc_replans_total", 'stage="merged"'),
                 count("pc_replans_total", 'stage="attempt"')), "percentunit"),
            stat("重规划后完整交付比例", fraction(count("pc_replanned_requests_total", 'outcome="delivered"'),
                 count("pc_replanned_requests_total")), "percentunit"),
            stat("重规划 Token（总量的子集）", count("pc_replan_tokens_total")),
            line("重规划请求结局 / 秒", agg("pc_replanned_requests_total", "outcome"), "{{outcome}}"),
            line("护栏事件 / 秒（17.3，服务级）", agg("guardrail_events_total", "kind,agent", scoped=False),
                 "{{kind}} · {{agent}}"),
        ]),
        ("pc-infra", "系统资源与基础设施", [
            line("抓取健康状态", "up", "{{job}} · {{instance}}"),
            line("Python CPU 核数", 'rate(process_cpu_seconds_total{job="polycoder"}[$__rate_interval])', "{{instance}}"),
            line("Python 常驻内存", 'process_resident_memory_bytes{job="polycoder"}', "{{instance}}", "bytes"),
            line("Prometheus 活跃序列", 'prometheus_tsdb_head_series{job="prometheus"}', "{{instance}}"),
            line("主机 CPU（可选）", '1 - avg by (instance) (rate(node_cpu_seconds_total{job="node",mode="idle"}[$__rate_interval]))',
                 "{{instance}}", "percentunit"),
            line("主机内存（可选）", '1 - node_memory_MemAvailable_bytes{job="node"} / node_memory_MemTotal_bytes{job="node"}',
                 "{{instance}}", "percentunit"),
            line("根分区可用空间（可选）", 'node_filesystem_avail_bytes{job="node",mountpoint="/"}',
                 "{{instance}}", "bytes"),
            line("Redis / MySQL 存活（可选）", 'redis_up{job="redis"} or mysql_up{job="mysql"}', "{{job}} · {{instance}}"),
            line("发送失败 / 秒", 'sum by (integration) (rate(alertmanager_notifications_failed_total{job="alertmanager"}[$__rate_interval]))',
                 "{{integration}}"),
            line("正在触发的告警", 'sum by (alertname) (ALERTS{alertstate="firing"})', "{{alertname}}"),
        ]),
    ]


def dashboard(uid, title, specs):
    panels = []
    for i, (kind, label, expr, unit, legend) in enumerate(specs):
        instant = kind == "stat"
        panels.append({
            "id": i+1, "title": label, "type": kind, "datasource": DS,
            "gridPos": {"x": 12*(i%2), "y": 8*(i//2), "w": 12, "h": 8},
            "fieldConfig": {"defaults": {"unit": unit, "noValue": "—"}, "overrides": []},
            "targets": [{"refId": "A", "expr": expr, "legendFormat": legend,
                         "range": not instant, "instant": instant, "datasource": DS}],
            "options": ({"reduceOptions": {"calcs": ["lastNotNull"], "values": False}}
                        if instant else {"legend": {"displayMode": "list", "placement": "bottom"}}),
        })
    variables = [] if uid == "pc-infra" else [{
        "type": "custom", "name": "channel", "label": "入口", "multi": True,
        "includeAll": True, "query": ",".join(CHANNELS),
        "current": {"text": "All", "value": "$__all"},
        "options": [{"text": name, "value": name, "selected": False} for name in CHANNELS],
    }]
    return {"uid": uid, "title": "PolyCoder · " + title, "tags": ["polycoder"],
            "schemaVersion": 39, "timezone": "browser", "refresh": "30s",
            "time": {"from": "now-1h", "to": "now"}, "editable": False,
            "templating": {"list": variables}, "panels": panels,
            "links": [{"type": "dashboards", "title": "PolyCoder", "tags": ["polycoder"],
                       "asDropdown": True, "includeVars": True, "keepTime": True}]}


def generate(dest):
    dest.mkdir(parents=True, exist_ok=True)
    dashboards = [dashboard(*spec) for spec in boards()]
    assert len({d["uid"] for d in dashboards}) == len(dashboards) == 8
    for d in dashboards:
        target = dest / (d["uid"] + ".json")
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp.replace(target)
    return dashboards


if __name__ == "__main__":
    result = generate(ROOT / "grafana/dashboards")
    print(f"生成 {len(result)} 个 Dashboard，共 {sum(len(d['panels']) for d in result)} 个面板")
