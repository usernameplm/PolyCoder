import { useState } from "react";
import {
  ArrowUp, Bot, CheckCircle2, CircleAlert, FlaskConical, GitFork, ListTree,
  LoaderCircle, Plus, Rows3, Square, Workflow,
} from "lucide-react";
import type { Doc, Run, Workspace } from "./api";
import { Graph, Lanes } from "./Activity";
import { FileIcon, statuses } from "./Explorer";

const example = "将每页条数限制在 1 到 100 之间。";
const categories: Record<string, string> = {
  spec_flaw: "规划缺陷", misalignment: "协作失配", verification_failure: "验证失败",
};

type Props = {
  mode: Workspace["mode"]; run: Run | null; file?: Doc;
  busy: boolean; dirty: boolean; start: (question: string, consent: boolean) => void;
  stop: () => void; reset: () => void;
};

function Composer({ mode, file, busy, dirty, start }: Props) {
  const [question, setQuestion] = useState("");
  const [consent, authorize] = useState(false);
  const live = mode === "live";
  const ready = file && !busy && !dirty && question.trim() && (!live || consent);
  return <form className="composer" onSubmit={e => {
    e.preventDefault();
    if (ready) start(question.trim(), consent);
  }}>
    <label htmlFor="question">任务需求</label>
    <div className="prompt">
      <textarea id="question" value={question} rows={5} disabled={busy} maxLength={4000}
        placeholder={live ? "描述期望的修改，或请 Agent 审查当前代码…" : example}
        onChange={e => { setQuestion(e.target.value); authorize(false); }}
        onKeyDown={e => {
          if ((e.metaKey || e.ctrlKey) && e.key === "Enter" && !e.nativeEvent.isComposing) {
            e.preventDefault();
            e.currentTarget.form?.requestSubmit();
          }
        }} />
      <div className="context-file" title={file?.path}>
        {file ? <><FileIcon path={file.path}/><span className="ellipsis">{file.path}</span></> : "请先打开文件"}
      </div>
    </div>
    {live && <label className="consent">
      <input type="checkbox" checked={consent} disabled={!file || busy}
        onChange={e => authorize(e.target.checked)} />
      允许本次任务将当前文件内容和需求发给配置的模型
    </label>}
    {dirty && <p className="warning"><CircleAlert/>请先保存或放弃未保存的编辑。</p>}
    <button type="submit" className="primary" disabled={!ready} title="⌘ / Ctrl + Enter">
      {busy ? <LoaderCircle className="spin"/> : <ArrowUp/>}发起任务
    </button>
    {!live && <div className="demo-note">
      <h3><FlaskConical/>离线练习</h3>
      <p>在 <code>src/page.py</code> 上试用分页示例。固定流程不会调用模型或运行项目测试。</p>
      {file?.path === "src/page.py" && <button className="link" type="button"
        disabled={busy || question === example} onClick={() => setQuestion(example)}>填入示例需求</button>}
    </div>}
  </form>;
}

function Progress({ run, busy, stop }: { run: Run; busy: boolean; stop: () => void }) {
  const [lanes, setLanes] = useState(false);
  const { usage, status } = run;
  const done = run.tasks.filter(t => t.state === "done").length;
  const checked = run.events.some(e => e.kind === "check.passed");
  return <div className="progress">
    <div className="run-meta">
      <span aria-live="polite" data-state={status}>
        {status === "running" ? <LoaderCircle className="spin"/> : <span>●</span>}{statuses[status]}
      </span>
      <span className="grow"/>
      {status === "running" && <button className="stop" disabled={busy} onClick={stop}><Square/>停止执行</button>}
    </div>
    <p className="goal">{run.question}</p>
    <div className="plan-caption">
      <h3><Workflow/>执行计划{run.plan_version > 0 && ` · v${run.plan_version}`}</h3>
      {!!run.tasks.length && <span>{done} / {run.tasks.length} 完成</span>}
    </div>
    <div className="segments">
      <button aria-pressed={!lanes} onClick={() => setLanes(false)}><GitFork/>依赖图</button>
      <button aria-pressed={lanes} onClick={() => setLanes(true)}><Rows3/>执行泳道</button>
    </div>
    {lanes ? <Lanes run={run}/> : <Graph tasks={run.tasks}/>}
    {checked && <p className="check"><CheckCircle2/>Python 语法通过 · 未执行项目测试</p>}
    {run.output && <div className="result">
      <h3><ListTree/>执行结果</h3><div className="answer">{run.output}</div>
    </div>}
    {usage.input_tokens != null && <div className="cost">
      <h3>本次用量</h3>
      <dl>
        <dt>输入 / 输出 Token</dt><dd>{usage.input_tokens.toLocaleString()} / {usage.output_tokens?.toLocaleString()}</dd>
        <dt>模型调用</dt><dd>{usage.turns ?? "—"} 轮</dd>
        <dt>估算费用</dt><dd>{usage.estimated_cost_usd == null ? "—" : `$${usage.estimated_cost_usd.toFixed(5)}`}</dd>
        {Object.entries(usage.failure_counts ?? {}).map(([key, count]) =>
          <div className="failure" key={key}><dt>{categories[key] ?? key}</dt><dd>{count} 次</dd></div>)}
      </dl>
    </div>}
  </div>;
}

export function AgentPanel(props: Props) {
  const { file, run, busy } = props;
  return <aside className="agent-panel">
    <div className="agent-title">
      <Bot/><h2>Agent 任务</h2>
      {run && run.status !== "running" && run.status !== "review" &&
        <button onClick={props.reset} disabled={busy}><Plus/>新任务</button>}
    </div>
    {run ? <Progress key={run.run_id} run={run} busy={busy} stop={props.stop}/> :
      <Composer key={`${file?.file_id}:${file?.version}`} {...props}/>}
  </aside>;
}
