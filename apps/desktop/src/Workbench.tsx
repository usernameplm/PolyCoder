import { lazy, Suspense, useEffect, useRef, useState, type ReactNode } from "react";
import {
  ArrowLeft, ChevronDown, ChevronUp, CircleAlert, FileCode2, FolderOpen, GitCompareArrows,
  LoaderCircle, LogOut, PanelLeft, RefreshCw, Save, SquareTerminal, Undo2, X, Check,
} from "lucide-react";
import { ApiError, type Client, type Doc, type Run, type Start, type Summary, type Workspace } from "./api";
import { AgentPanel } from "./AgentPanel";
import { Explorer, FileIcon } from "./Explorer";
import { Editor, language } from "./Editor";
import { Output } from "./Activity";

const Monitor = lazy(() => import("./Monitor"));
const wide = matchMedia("(min-width: 1060px)");
const message = (err: unknown) => err instanceof Error ? err.message : "操作未完成，请重试";

type Tab = Doc & { draft: string };
type Props = {
  api: Client; ws: Workspace; brand: ReactNode; switcher: ReactNode;
  theme: "dark" | "light"; disconnect: () => void;
};

export default function Workbench({ api, ws, theme, brand, switcher, disconnect }: Props) {
  const [session] = useState(() => crypto.randomUUID());
  const [tabs, setTabs] = useState<Tab[]>([]);
  const [active, select] = useState("");
  const [run, setRun] = useState<Run | null>(null);
  const [monitoring, monitor] = useState(false);
  const [sidebar, showSidebar] = useState(wide.matches);
  const [output, showOutput] = useState(true);
  const [recent, history] = useState<Summary[]>([]);
  const [error, report] = useState("");
  const [busy, setBusy] = useState(false);
  const [retry, reconnect] = useState(0);
  const [discard, confirmDiscard] = useState(false);
  const pending = useRef<Start | null>(null);
  const inFlight = useRef(false);
  const file = tabs.find(t => t.file_id === active);
  const dirty = new Set(tabs.filter(t => t.draft !== t.content).map(t => t.file_id));
  const running = run?.status === "running";
  const locked = busy || running;
  const proposal = run?.status === "review" ? run.proposal : null;
  const conflicted = !!proposal && run?.base_version !== file?.version;

  useEffect(() => {
    const resize = () => showSidebar(wide.matches);
    wide.addEventListener("change", resize);
    return () => wide.removeEventListener("change", resize);
  }, []);
  useEffect(() => {
    if (!dirty.size) return;
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ""; };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty.size]);
  useEffect(() => {
    const ctrl = new AbortController();
    void api.recent(ctrl.signal).then(rows => { if (!ctrl.signal.aborted) history(rows); })
      .catch(e => { if (!ctrl.signal.aborted) report(message(e)); });
    return () => ctrl.abort();
  }, [api, run?.run_id, run?.status, retry]);
  useEffect(() => {
    if (!run || !running) return;
    const ctrl = new AbortController();
    void api.watch(run.run_id, next => setRun(prev =>
      prev?.run_id === next.run_id && next.seq > prev.seq ? next : prev
    ), ctrl.signal).catch(e => { if (!ctrl.signal.aborted) report(message(e)); });
    return () => ctrl.abort();
  }, [api, run?.run_id, running, retry]);

  async function act(action: () => Promise<void>) {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true); report(""); confirmDiscard(false);
    try { await action(); }
    catch (err) { report(message(err)); }
    finally { inFlight.current = false; setBusy(false); }
  }

  function install(doc: Doc) {
    const next = { ...doc, draft: doc.content };
    setTabs(old => old.some(t => t.file_id === doc.file_id)
      ? old.map(t => t.file_id === doc.file_id ? next : t) : [...old, next]);
    select(doc.file_id);
  }
  useEffect(() => {
    const demo = ws.mode === "mock" && ws.files.find(f => f.path === "src/page.py");
    if (demo) void act(async () => install(await api.read(demo.file_id)));
  }, [api, ws]);

  function open(id: string) {
    if (!wide.matches) showSidebar(false);
    if (id === active || locked) return;
    void act(async () => {
      if (!tabs.some(t => t.file_id === id)) install(await api.read(id));
      select(id); setRun(null);
    });
  }
  function close(id: string) {
    if (locked || dirty.has(id)) return;
    const remaining = tabs.filter(t => t.file_id !== id);
    setTabs(remaining);
    if (active === id) {
      select(remaining.at(-1)?.file_id ?? ""); setRun(null); confirmDiscard(false);
    }
  }
  function save() {
    if (locked || !file || !dirty.has(active) || proposal) return;
    void act(async () => { install(await api.save(file, file.draft)); setRun(null); });
  }
  async function inspect(id: string) {
    if (dirty.size) return;
    const next = await api.run(id);
    if (!next.is_repo_run && next.file_id && ws.files.some(f => f.file_id === next.file_id)) {
      install(await api.read(next.file_id));
    }
    setRun(next);
    if (!wide.matches) showSidebar(false);
  }
  function start(question: string, allow_model: boolean) {
    if (!file || dirty.size || locked || proposal) return;
    void act(async () => {
      // 响应丢失时可安全重试同一次提交；改变文件、问题或授权即视为新请求。
      const old = pending.current;
      if (!old || old.file_id !== active || old.base_version !== file.version ||
          old.question !== question || old.allow_model !== allow_model) {
        pending.current = {
          request_id: crypto.randomUUID(), session_id: session, question, allow_model,
          file_id: active, base_version: file.version,
        };
      }
      const created = await api.start(pending.current!);
      await inspect(created.run_id);
      pending.current = null;
    });
  }
  function decide(action: "accept" | "reject" | "undo") {
    if (!run || run.file_id !== active || dirty.size || locked) return;
    void act(async () => {
      try {
        const result = await api.decide(run, action);
        setRun(result);
        install(await api.read(result.file_id));
      } catch (err) {
        // 另一窗口已审批或磁盘版本改变时，由服务器重新确认状态，绝不自动覆盖。
        if (err instanceof ApiError && err.status === 409) await inspect(run.run_id);
        throw err;
      }
    });
  }

  function decideRepo(action: "accept" | "reject") {
    if (!run || !run.is_repo_run || !run.patch_id || dirty.size || locked) return;
    void act(async () => {
      try {
        const result = await api.decideRepo(run, action);
        setRun(result);
        if (action === "accept" && active) {
          install(await api.read(active));
        }
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) await inspect(run.run_id);
        throw err;
      }
    });
  }
  function resumeRepo() {
    if (!run || !run.is_repo_run || !run.checkpoint_id || dirty.size || locked) return;
    void act(async () => {
      const result = await api.resumeRepo(run.run_id);
      setRun(result);
    });
  }

  return <>
    <header className="topbar">
      {brand}
      {!monitoring && <button className="icon" title="显示或隐藏侧栏" aria-label="显示或隐藏侧栏"
        aria-expanded={sidebar} onClick={() => showSidebar(!sidebar)}><PanelLeft/></button>}
      <span className="divider"/>
      <div className="project"><FolderOpen/><span className="ellipsis">{ws.name}</span></div>
      <div className="grow"/>
      {monitoring && <button className="back" onClick={() => monitor(false)}><ArrowLeft/>返回工作台</button>}
      <span className="mode" title="当前已配对的工作区"><span/>{ws.mode === "live" ? "真实模型" : "离线演示"}</span>
      {switcher}
      <button className="icon" aria-label="断开查看" title={dirty.size ? "请先处理未保存内容" : "断开查看（不会取消执行）"}
        disabled={!!dirty.size || busy} onClick={disconnect}><LogOut/></button>
    </header>
    {error && <div className="error" role="alert">
      <CircleAlert/>{error}<span className="grow"/>
      <button onClick={() => { report(""); reconnect(n => n + 1); }}>刷新运行状态</button>
      <button className="icon" aria-label="关闭提示" onClick={() => report("")}><X/></button>
    </div>}
    {monitoring && <Suspense fallback={<div className="loading"><LoaderCircle className="spin"/>加载监控中心…</div>}>
      <Monitor api={api}/>
    </Suspense>}
    <main hidden={monitoring} className={`desk ${sidebar ? "with-sidebar" : ""}`}>
      {sidebar && <>
        <button aria-label="收起文件栏" className="scrim" onClick={() => showSidebar(false)} />
        <Explorer active={active} locked={locked} dirty={dirty} ws={ws} recent={recent}
          selected={run?.run_id} open={open} inspect={id => act(() => inspect(id))}
          monitor={() => monitor(true)} close={() => showSidebar(false)}/>
      </>}
      <section className="work" aria-label="代码与变更">
        <div className="tabs">
          {tabs.map(t => <div className={`tab ${active === t.file_id ? "active" : ""}`} key={t.file_id}>
            <button disabled={locked} aria-pressed={active === t.file_id} title={t.path} onClick={() => open(t.file_id)}>
              <FileIcon path={t.path}/><span className="ellipsis">{t.path.split("/").pop()}</span>
            </button>
            {dirty.has(t.file_id) ? <span className="unsaved" title="未保存"/> :
              <button className="close-tab icon" aria-label={`关闭 ${t.path}`} onClick={() => close(t.file_id)}
                disabled={locked}><X/></button>}
          </div>)}
        </div>
        {!file ? <div className="empty">
          {busy ? <LoaderCircle className="spin"/> : <FileCode2/>}
          <h2>{busy ? "正在读取…" : "打开项目文件"}</h2>
          {!busy && <button onClick={() => showSidebar(true)}><FolderOpen/>浏览文件</button>}
        </div> : <>
          <div className="editor-bar">
            {proposal && <GitCompareArrows/>}
            <span className="ellipsis" title={file.path}>{file.path}</span>
            <span className="grow"/>
            {proposal ? <>
              <button disabled={busy} onClick={() => decide("reject")}><X/>拒绝</button>
              <button className="primary" disabled={busy || conflicted} onClick={() => decide("accept")}><Check/>接受并写入</button>
            </> : discard ? <>
              <button onClick={() => confirmDiscard(false)}>取消</button>
              <button className="stop" onClick={() => act(async () => {
                install(await api.read(active)); setRun(null);
              })}>确认放弃编辑</button>
            </> : <>
              {run?.status === "applied" && <button disabled={locked || !!dirty.size} onClick={() => decide("undo")}><Undo2/>撤销这次应用</button>}
              <button className="icon" title={dirty.has(active) ? "放弃当前编辑并重读" : "重读文件"}
                aria-label="重读文件" disabled={locked} onClick={() => {
                  if (dirty.has(active)) confirmDiscard(true);
                  else void act(async () => install(await api.read(active)));
                }}><RefreshCw/></button>
              <button disabled={locked || !dirty.has(active)} onClick={save} title="⌘ / Ctrl + S"><Save/>保存</button>
            </>}
          </div>
          {conflicted && <div className="error">磁盘已变化。请拒绝旧候选，重新发起任务。</div>}
          {proposal && <div className="compare"><span>原文</span><span>候选修改</span></div>}
          <Editor key={`${active}:${file.version}`} path={file.path} text={file.draft}
            theme={theme} readOnly={locked || discard} proposal={proposal} save={save}
            edit={draft => setTabs(old => old.map(t => t.file_id === active ? { ...t, draft } : t))} />
        </>}
        <button className="output-title" aria-expanded={output} onClick={() => showOutput(!output)}>
          <SquareTerminal/>运行输出<small>只读</small><span className="grow"/>{output ? <ChevronDown/> : <ChevronUp/>}
        </button>
        {output && (run ? <Output run={run} theme={theme}/> : <div className="standby">等待任务启动…</div>)}
      </section>
      <AgentPanel mode={ws.mode} run={run} file={file} dirty={!!dirty.size} busy={busy}
        start={start} reset={() => setRun(null)}
        decideRepo={decideRepo} resumeRepo={resumeRepo}
        stop={() => { if (run) void act(async () => setRun(await api.cancel(run.run_id))); }} />
    </main>
    <footer className="statusbar">
      <LockLabel/>
      <div className="grow"/>
      {file && <><span>{file.draft.split("\n").length} 行</span><span>UTF-8</span><span>LF</span>
        <span>{language(file.path)}</span></>}
    </footer>
  </>;
}

function LockLabel() {
  return <span className="connection">本机 · 127.0.0.1:8016</span>;
}
