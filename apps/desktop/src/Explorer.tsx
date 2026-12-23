import { useState } from "react";
import {
  Braces, ChartNoAxesCombined, ChevronDown, ChevronRight, FileCode2, FileText,
  Folder, FolderOpen, History, Search, X,
} from "lucide-react";
import type { Entry, State, Summary, Workspace } from "./api";

export const statuses: Record<State, string> = {
  running: "执行中", review: "待审阅", done: "只读完成", failed: "失败",
  cancelled: "已取消", applied: "已接受", rejected: "已拒绝", undone: "已撤销",
};

export function FileIcon({ path }: { path: string }) {
  const ext = path.split(".").pop()?.toLowerCase();
  if (ext === "md") return <FileText className="md"/>;
  if (ext === "json" || ext === "css") return <Braces className={ext}/>;
  return <FileCode2 className={ext === "py" ? "py" : "ts"}/>;
}

type TreeProps = {
  active: string; files: Entry[]; locked: boolean; dirty: Set<string>;
  open: (id: string) => void; searching: boolean;
};

function Tree({ prefix = "", ...props }: TreeProps & { prefix?: string }) {
  const [folded, setFolded] = useState<Set<string>>(new Set());
  const folders = new Map<string, Entry[]>();
  const leaves: Entry[] = [];
  for (const file of props.files) {
    const name = file.path.slice(prefix.length);
    const slash = name.indexOf("/");
    if (slash === -1) leaves.push(file);
    else {
      const folder = name.slice(0, slash);
      if (!folders.has(folder)) folders.set(folder, []);
      folders.get(folder)!.push(file);
    }
  }
  return <ul className="tree">
    {[...folders].map(([name, files]) => {
      const expanded = props.searching || !folded.has(name);
      return <li key={name}>
        <button aria-expanded={expanded} title={prefix + name} onClick={() => {
          const next = new Set(folded);
          if (expanded) next.add(name); else next.delete(name);
          setFolded(next);
        }}>
          {expanded ? <><ChevronDown/><FolderOpen/></> : <><ChevronRight/><Folder/></>}
          <span className="ellipsis">{name}</span>
        </button>
        {expanded && <Tree {...props} files={files} prefix={`${prefix}${name}/`} />}
      </li>;
    })}
    {leaves.map(f => <li key={f.file_id}>
      <button className="tree-file" title={f.path} disabled={props.locked}
        aria-pressed={props.active === f.file_id} onClick={() => props.open(f.file_id)}>
        <FileIcon path={f.path}/><span className="ellipsis">{f.path.slice(prefix.length)}</span>
        {props.dirty.has(f.file_id) && <span className="unsaved" aria-label="未保存" />}
      </button>
    </li>)}
  </ul>;
}

type Props = Omit<TreeProps, "files" | "searching"> & {
  ws: Workspace; recent: Summary[]; selected?: string; inspect: (id: string) => void;
  monitor: () => void; close: () => void;
};

export function Explorer({ ws, recent, selected, inspect, monitor, close, ...tree }: Props) {
  const [query, filter] = useState("");
  const [searching, show] = useState(false);
  const files = ws.files.filter(f => f.path.toLowerCase().includes(query.trim().toLowerCase()));
  function toggleSearch() {
    filter("");
    show(!searching);
  }
  return <nav className="explorer" aria-label="项目导航">
    <div className="explorer-title">
      <h2>项目文件</h2><div className="grow"/>
      <button className="icon" aria-label="查找文件" title="查找文件" aria-pressed={searching} onClick={toggleSearch}><Search/></button>
      <button className="icon narrow-only" aria-label="关闭侧栏" onClick={close}><X/></button>
    </div>
    {searching && <input autoFocus className="search" placeholder="按路径筛选" type="search" aria-label="按路径筛选"
      value={query} onChange={e => filter(e.target.value)} onKeyDown={e => { if (e.key === "Escape") toggleSearch(); }} />}
    <div className="files">
      <Tree {...tree} files={files} searching={!!query} />
      {!files.length && <p className="hint">{query ? "未找到匹配文件" : "请在项目的 src 或 tests 目录中放入可编辑的文本文件，再重启服务。"}</p>}
      {ws.truncated && <p className="hint">已达到 500 个文件的清单上限。</p>}
    </div>
    <div className="explorer-title history-title"><History/><h2>最近运行</h2></div>
    <div className="history">
      {!recent.length && <p className="hint">暂无运行记录</p>}
      {recent.map(r => <button key={r.run_id} disabled={tree.locked || !!tree.dirty.size}
        title={`${r.path} · ${r.question}`} aria-pressed={r.run_id === selected} onClick={() => inspect(r.run_id)}>
        <span className="ellipsis">{r.question}</span>
        <span className="history-info"><span data-state={r.status}>● {statuses[r.status]}</span>
          <time>{new Date(r.started_at).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })}</time>
        </span>
      </button>)}
    </div>
    <div className="nav-footer">
      <button className="monitor-link" onClick={monitor}><ChartNoAxesCombined/>监控中心<div className="grow"/><ChevronRight/></button>
    </div>
  </nav>;
}
