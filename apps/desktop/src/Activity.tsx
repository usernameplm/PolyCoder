import { useEffect, useRef } from "react";
import { BookOpen, Bug, CircleCheck, ClipboardCheck, CodeXml, FileSearch, ListTree, Workflow } from "lucide-react";
import { Terminal } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";
import type { Run, Step } from "./api";

const agents = {
  knowledge_agent: { label: "知识检索", Icon: BookOpen },
  code_writer: { label: "代码编写", Icon: CodeXml },
  code_reviewer: { label: "代码审查", Icon: FileSearch },
  test_writer: { label: "测试设计", Icon: ClipboardCheck },
  debugger: { label: "调试修复", Icon: Bug },
  Coordinator: { label: "调度器", Icon: Workflow },
};
const agent = (id: string) => Object.hasOwn(agents, id)
  ? agents[id as keyof typeof agents] : { label: id, Icon: ListTree };
const states: Record<string, string> = {
  pending: "等待中", started: "执行中", done: "完成", failed: "失败", skipped: "跳过", cancelled: "取消",
};
const actions: Record<string, string> = {
  "run.started": "开始执行", "plan.created": "生成计划", "plan.replaced": "局部重规划",
  "tool.called": "调用工具", "check.passed": "语法通过(未测)", "test.passed": "独立测试通过", "run.review": "等待审阅",
  "run.done": "只读完成", "run.cancelled": "已取消", "run.failed": "任务失败",
  "run.applied": "已写入", "run.rejected": "已拒绝", "run.undone": "已撤销",
};
const time = (at: string) => new Date(at).toLocaleTimeString("zh-CN", { hour12: false });

// 每层只放前置已就绪的节点。位置用百分比，在小面板里允许多列横向滚动。
export function Graph({ tasks }: { tasks: Step[] }) {
  if (!tasks.length) return <p className="hint">本次还没有子任务。</p>;
  const points = new Map<string, { x: number; y: number; cols: number }>();
  let cols = 1, y = 0;
  while (points.size < tasks.length) {
    const ready = tasks.filter(t => !points.has(t.id) && t.depends_on.every(d => points.has(d)));
    if (!ready.length) return <p role="alert">任务依赖重复、缺失或成环，请检查计划。</p>;
    ready.forEach((t, i) => points.set(t.id, { x: (i + 0.5) * 100 / ready.length, y, cols: ready.length }));
    cols = Math.max(cols, ready.length);
    y += 74;
  }
  return <div className="graph-scroll">
    <div className="graph" role="list" aria-label="任务依赖，从上到下"
      style={{ minWidth: cols * 165, height: y - 20 }}>
      <svg aria-hidden="true" viewBox={`0 0 100 ${y - 20}`} preserveAspectRatio="none">
        {tasks.flatMap(t => t.depends_on.map(d => {
          const a = points.get(d)!, b = points.get(t.id)!;
          return <path key={`${d}:${t.id}`} d={`M${a.x} ${a.y + 54} V${b.y - 10} H${b.x} V${b.y}`}
            stroke="currentColor" fill="none" vectorEffect="non-scaling-stroke" strokeWidth="1.6"/>;
        }))}
      </svg>
      {tasks.map(t => {
        const pos = points.get(t.id)!;
        const { Icon, label } = agent(t.agent);
        return <div className="node" key={t.id} role="listitem"
          title={`${t.agent} · 前置：${t.depends_on.join(", ") || "无"}`}
          style={{ top: pos.y, left: `${pos.x}%`, width: `calc(${100 / pos.cols}% - 10px)` }}>
          <span className="role-icon"><Icon/></span>
          <div className="grow ellipsis"><strong>{label}</strong><small className="ellipsis">{t.id} · {t.agent}</small></div>
          <span data-state={t.state}>{t.state === "done" && <CircleCheck/>}{states[t.state] ?? t.state}</span>
        </div>;
      })}
    </div>
  </div>;
}

export function Lanes({ run }: { run: Run }) {
  const events = run.events.filter(e => e.task_id || e.kind === "plan.replaced");
  const names = [...new Set(events.map(e => e.agent))];
  if (!names.length) return <p className="hint">暂无执行记录。</p>;
  return <div className="lanes" style={{ gridTemplateColumns: `repeat(${names.length}, minmax(98px, 1fr))` }}>
    {names.map(a => <strong key={a} title={a}>{agent(a).label}</strong>)}
    {events.map((e, i) => {
      const state = e.kind.split(".")[1];
      return <span key={e.seq} data-state={state}
        style={{ gridColumn: names.indexOf(e.agent) + 1, gridRow: i + 2 }}
        title={`${time(e.at)} · v${e.plan_version} ${e.task_id} ${e.detail}`}>
        {e.task_id || `v${e.plan_version}`} · {actions[e.kind] ?? states[state] ?? state}
      </span>;
    })}
  </div>;
}

const clean = (s: string) => s.replace(/[\u0000-\u001f\u007f-\u009f]/g, " ");

export function Output({ run, theme }: { run: Run; theme: "light" | "dark" }) {
  const host = useRef<HTMLDivElement>(null);
  const current = useRef<Terminal | null>(null);
  const cursor = useRef(0);
  useEffect(() => {
    const term = new Terminal({
      disableStdin: true, convertEol: true, fontSize: 12, lineHeight: 1.4, cursorStyle: "bar",
      fontFamily: 'Menlo, Consolas, monospace', scrollback: 400,
      theme: theme === "dark"
        ? { background: "#12161d", foreground: "#dbe2ec", blue: "#82afff", green: "#63d7b4", red: "#ff8d87", brightBlack: "#8995a7" }
        : { background: "#ffffff", foreground: "#303c50", blue: "#215baa", green: "#107859", red: "#b13e39", brightBlack: "#687689" },
    });
    const fit = new FitAddon();
    term.loadAddon(fit);
    term.open(host.current!);
    current.current = term;
    cursor.current = 0;
    const observer = new ResizeObserver(([e]) => {
      if (e.contentRect.width && e.contentRect.height) fit.fit();
    });
    observer.observe(host.current!);
    return () => { observer.disconnect(); current.current = null; term.dispose(); };
  }, [theme, run?.run_id]);
  useEffect(() => {
    const term = current.current!;
    if (!run) return;
    for (const e of run.events) {
      if (e.seq <= cursor.current) continue;
      const state = e.kind.split(".")[1];
      const color = state === "failed" ? 31 : ["passed", "done", "applied"].includes(state) ? 32 : 34;
      const label = actions[e.kind] ?? states[state] ?? e.kind;
      const detail = e.kind === "run.failed" ? run.output : e.detail;
      term.writeln(`\x1b[90m${time(e.at)}\x1b[0m  \x1b[${color}m${clean(label)}\x1b[0m  ` +
        `${clean(e.agent)} ${clean(e.task_id)} ${clean(detail)}`);
      cursor.current = e.seq;
    }
    term.scrollToBottom();
  }, [run, theme]);
  return <div className="terminal" aria-label="运行输出，只读" ref={host}/>;
}
