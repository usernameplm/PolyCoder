import { useState } from "react";
import {
  ArrowUp, Bot, Check, CheckCircle2, CircleAlert, FileDiff, FlaskConical, GitFork, ListTree,
  LoaderCircle, Plus, RotateCcw, Rows3, ShieldAlert, Square, Workflow, X,
} from "lucide-react";
import type { Doc, Run, Workspace } from "./api";
import { Graph, Lanes } from "./Activity";
import { FileIcon, statuses } from "./Explorer";

const example = "将每页条数限制在 1 到 100 之间。";
const categories: Record<string, string> = {
  spec_flaw: "规划缺陷", misalignment: "协作失配", verification_failure: "验证失败",
};
const approvalLabels: Record<string, string> = {
  not_required: "无需审批",
  pending: "待人工审阅",
  accepted: "已采纳",
  rejected: "已拒绝",
  stale: "候选已过期（磁盘变更）",
};

type Props = {
  mode: Workspace["mode"]; run: Run | null; file?: Doc;
  busy: boolean; dirty: boolean; start: (question: string, consent: boolean) => void;
  stop: () => void; reset: () => void;
  decideRepo?: (action: "accept" | "reject") => void;
  resumeRepo?: () => void;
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

function VerificationCard({ run, busy, decideRepo, resumeRepo }: {
  run: Run; busy: boolean;
  decideRepo?: (action: "accept" | "reject") => void;
  resumeRepo?: () => void;
}) {
  const checkedSyntaxOnly = run.events.some(e => e.kind === "check.passed");
  const v = run.verification ?? "not_required";
  const ap = run.approval ?? "not_required";
  const report = run.test_report;

  return <>
    {v === "passed" && report ? (
      <div className="repo-card ok-card">
        <h3><CheckCircle2/>独立测试裁决通过</h3>
        <dl className="meta-grid">
          {run.patch_id && <><dt>补丁编号</dt><dd><code>{run.patch_id}</code></dd></>}
          <dt>测试报告</dt><dd><code>{report.report_id.slice(0, 12)}</code></dd>
          <dt>目标 / 回归</dt><dd>F2P {report.fail_to_pass.length} 通过 · P2P {report.pass_to_pass.length} 通过</dd>
          <dt>审批状态</dt><dd>{approvalLabels[ap] ?? ap}</dd>
        </dl>
      </div>
    ) : (v === "failed" || v === "infra_error") ? (
      <div className="repo-card bad-card" role="alert">
        <h3><ShieldAlert/>{v === "infra_error" ? "测试环境异常（未验证通过）" : "独立验证未通过"}</h3>
        {run.patch_id && <p className="hint">候选 <code>{run.patch_id}</code> 未满足验收条件，禁止采纳。</p>}
        {run.checkpoint_id && resumeRepo && run.status === "failed" && (
          <button type="button" disabled={busy} onClick={resumeRepo}>
            <RotateCcw/>从检查点 <code>{run.checkpoint_id.slice(0, 10)}</code> 恢复
          </button>
        )}
      </div>
    ) : checkedSyntaxOnly || v === "unverified" ? (
      <p className="warning">
        <CircleAlert/>仅完成 Python 语法检查 · 未执行独立项目测试（unverified · {approvalLabels[ap] ?? ap}）
      </p>
    ) : null}

    {run.is_repo_run && run.patch_id && (
      <div className="repo-card">
        <h3><FileDiff/>仓库多文件补丁 · {run.changed_files?.length ?? 0} 个文件</h3>
        {!!run.changed_files?.length && (
          <ul className="changed-files">
            {run.changed_files.map(p => <li key={p}><code>{p}</code></li>)}
          </ul>
        )}
        {run.unified_diff && (
          <details className="diff-details">
            <summary>查看统一 Diff</summary>
            <pre className="diff-preview">{run.unified_diff}</pre>
          </details>
        )}
        {ap === "stale" && (
          <p className="warning" role="alert"><CircleAlert/>目标仓库或受影响文件在外部发生变更，候选已转为 stale。</p>
        )}
        {run.status === "review" && decideRepo && (
          <div className="repo-actions">
            <button type="button" disabled={busy} onClick={() => decideRepo("reject")}><X/>拒绝补丁</button>
            <button type="button" className="primary" disabled={busy || ap === "stale" || v !== "passed"}
              onClick={() => decideRepo("accept")}><Check/>采纳多文件补丁</button>
          </div>
        )}
      </div>
    )}
  </>;
}

function Progress({ run, busy, stop, decideRepo, resumeRepo }: {
  run: Run; busy: boolean; stop: () => void;
  decideRepo?: (action: "accept" | "reject") => void;
  resumeRepo?: () => void;
}) {
  const [lanes, setLanes] = useState(false);
  const { usage, status } = run;
  const done = run.tasks.filter(t => t.state === "done").length;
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
    <VerificationCard run={run} busy={busy} decideRepo={decideRepo} resumeRepo={resumeRepo}/>
    {run.output && <div className="result">
      <h3><ListTree/>执行结果</h3><div className="answer">{run.output}</div>
    </div>}
    {usage.input_tokens != null && <div className="cost">
      <h3>本次用量</h3>
      <dl>
        <dt>输入 / 输出 Token</dt><dd>{usage.input_tokens.toLocaleString()} / {usage.output_tokens?.toLocaleString()}</dd>
        <dt>模型调用</dt><dd>{usage.turns ?? "—"} 轮</dd>
        <dt>估算费用</dt><dd>{usage.estimated_cost_usd == null ? "—" : `$${usage.estimated_cost_usd.toFixed(5)}`}</dd>
        {!!run.recovery_count && <><dt>检查点恢复</dt><dd>{run.recovery_count} 次</dd></>}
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
    {run ? <Progress key={run.run_id} run={run} busy={busy} stop={props.stop}
      decideRepo={props.decideRepo} resumeRepo={props.resumeRepo}/> :
      <Composer key={`${file?.file_id}:${file?.version}`} {...props}/>}
  </aside>;
}
