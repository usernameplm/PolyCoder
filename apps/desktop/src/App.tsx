import { lazy, Suspense, useLayoutEffect, useState } from "react";
import {
  ArrowRight, ChevronDown, CodeXml, Eye, EyeOff, FileCheck2, GitBranch,
  KeyRound, LoaderCircle, LockKeyhole, Moon, Sun, TerminalSquare,
} from "lucide-react";
import icon from "../app-icon.svg";
import { client, type Client, type Workspace } from "./api";

const Workbench = lazy(() => import("./Workbench"));
type Connection = { api: Client; ws: Workspace };

function Pair({ connect }: { connect: (c: Connection) => void }) {
  const [busy, setBusy] = useState(false);
  const [visible, show] = useState(false);
  const [error, setError] = useState("");
  return <main className="pairing">
    <div className="pair-card">
      <div className="motif" aria-hidden="true">
        <svg viewBox="0 0 320 300" fill="none">
          <path d="M32 150H288M84 66H125Q138 66 138 79V221Q138 234 151 234H236" />
          <path d="M236 66H195Q182 66 182 79V221Q182 234 169 234H84" />
          <circle cx="32" cy="150" r="3"/><circle cx="288" cy="150" r="3"/>
        </svg>
        <i><CodeXml/></i><i><GitBranch/></i><i><TerminalSquare/></i><i><FileCheck2/></i>
        <img src={icon} alt="" width="74" height="74" />
      </div>
      <form onSubmit={async e => {
        e.preventDefault();
        if (busy) return;
        const api = client(String(new FormData(e.currentTarget).get("token")).trim());
        setBusy(true);
        setError("");
        try { connect({ api, ws: await api.workspace() }); }
        catch (err) { setError(err instanceof Error ? err.message : "连接失败"); }
        finally { setBusy(false); }
      }}>
        <h1>连接工作台</h1>
        <p className="muted">输入启动桌面服务时生成的本机配对码。</p>
        <label htmlFor="pair-code">本机配对码</label>
        <div className="password">
          <KeyRound size={17} />
          <input id="pair-code" name="token" type={visible ? "text" : "password"} required
            autoFocus autoComplete="off" spellCheck={false} placeholder="粘贴终端中的配对码" />
          <button className="icon" type="button" aria-label={visible ? "隐藏配对码" : "显示配对码"}
            onClick={() => show(!visible)}>{visible ? <EyeOff/> : <Eye/>}</button>
        </div>
        {error && <p role="alert">{error}</p>}
        <button type="submit" className="primary" disabled={busy}>
          {busy ? <><LoaderCircle className="spin"/>正在连接</> : <>连接本机服务<ArrowRight/></>}
        </button>
        <details>
          <summary>如何获取配对码？<ChevronDown/></summary>
          在 <code>apps/desktop</code> 下执行 <code>npm run demo</code> 体验临时项目。
          已指定 <code>PC_DESKTOP_TOKEN</code> 时，请使用该值。
        </details>
      </form>
    </div>
    <span className="local-note"><LockKeyhole size={14}/>仅连接本机 · 127.0.0.1:8016</span>
  </main>;
}

export function App() {
  const [connection, connect] = useState<Connection | null>(null);
  const [theme, setTheme] = useState<"dark" | "light">(() => {
    const preferred = localStorage.getItem("polycoder.theme");
    if (preferred === "dark" || preferred === "light") return preferred;
    return matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  });
  useLayoutEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem("polycoder.theme", theme);
  }, [theme]);
  const label = theme === "dark" ? "切换到浅色模式" : "切换到深色模式";
  const brand = <div className="brand"><img src={icon} width={26} height={26} alt=""/>PolyCoder</div>;
  const switcher = <button type="button" className="icon" title={label} aria-label={label}
    onClick={() => setTheme(theme === "dark" ? "light" : "dark")}>{theme === "dark" ? <Sun/> : <Moon/>}</button>;

  return <div className="app">
    {connection ? <Suspense fallback={<div className="loading"><LoaderCircle className="spin"/>正在打开工作台…</div>}>
      <Workbench {...connection} theme={theme} brand={brand} switcher={switcher} disconnect={() => connect(null)} />
    </Suspense> : <>
      <header className="topbar">{brand}<span className="product">Desktop</span><div className="grow"/>{switcher}</header>
      <Pair connect={connect}/>
    </>}
  </div>;
}
