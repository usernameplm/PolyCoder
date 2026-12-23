import { useCallback, useEffect, useRef, useState } from "react";
import { Activity, ArrowUpRight, ChartNoAxesCombined, Coins, KeyRound, LockKeyhole, Radio, RefreshCw, Workflow } from "lucide-react";
import * as echarts from "echarts/core";
import { BarChart, LineChart } from "echarts/charts";
import { AriaComponent, GridComponent, LegendComponent, TooltipComponent } from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import { ApiError, type Client } from "./api";
import "./monitor.css";

echarts.use([BarChart, LineChart, GridComponent, LegendComponent, TooltipComponent, AriaComponent, CanvasRenderer]);
type Sample = { labels: Record<string, string>; points: [number, number | null][] };
type Metrics = Record<string, Sample[] | null>;
type Overview = { end: number; metrics: Metrics; unavailable: string[] };
type Entry = { at: number; channel: string; outcome: string; ms: number; trace_id: string };
type Span = { id: string; parent: string; name: string; at: number; ms: number };
type Value = number | null;
const sources: Record<string, string> = {
  all: "全部入口", desktop: "桌面", web: "浏览器", feishu: "飞书", cli: "命令行", api: "API",
};
const pages = ["运行概览", "模型与费用", "多 Agent 协作", "日志与链路"];
const icons = [Activity, Coins, Workflow, Radio];
const windows = { "15m": "最近 15 分钟", "1h": "最近 1 小时", "6h": "最近 6 小时", "24h": "最近 24 小时" };
const fmt = (n: Value, digits = 0) => n == null ? "—" : n.toLocaleString("zh-CN", {
  maximumFractionDigits: digits,
});
const ratio = (a: Value, b: Value) => a == null || !b ? "—" : `${fmt(100*a/b, 1)}%`;
const when = (ms: number) => new Date(ms).toLocaleString("zh-CN", { hour12: false });
const keys = (rows: Sample[] | null, key: string) =>
  [...new Set((rows ?? []).map(row => row.labels[key]))].sort();

function sum(m: Metrics, name: string, where: Record<string, string> = {}): Value {
  const values = (m[name] ?? [])
    .filter(row => Object.entries(where).every(([k, v]) => row.labels[k] === v))
    .map(row => row.points.at(-1)?.[1])
    .filter((n): n is number => n != null && Number.isFinite(n));
  return values.length ? values.reduce((a, b) => a + b, 0) : null;
}

function Chart({ title, rows, group, bars = false }: {
  title: string; rows: Sample[] | null; group: string; bars?: boolean;
}) {
  const host = useRef<HTMLDivElement>(null);
  const [chart, setChart] = useState<echarts.ECharts | null>(null);
  const visible = !!rows?.length;
  useEffect(() => {
    if (!visible) return;
    const instance = echarts.init(host.current!);
    setChart(instance);
    const size = new ResizeObserver(() => instance.resize());
    size.observe(host.current!);
    return () => { size.disconnect(); instance.dispose(); };
  }, [visible]);
  useEffect(() => {
    if (!chart || chart.isDisposed()) return;
    if (!rows?.length) { chart.clear(); return; }
    const label = (id: string) => sources[id] ?? id;
    const names = keys(rows, group);
    const series = bars ? [{
      type: "bar", name: title, data: names.map(name => sum({ rows }, "rows", { [group]: name })),
    }] : rows.map(row => ({
      name: label(row.labels[group]), type: "line", showSymbol: false, connectNulls: false,
      data: row.points,
    }));
    function paint() {
      const styles = getComputedStyle(host.current!);
      const color = styles.getPropertyValue("--muted").trim();
      const line = styles.getPropertyValue("--line").trim();
      chart!.setOption({
      animation: false, aria: { enabled: true }, textStyle: { color },
      color: ["#5196f3", "#20ad94", "#df9145", "#8971e0", "#cf6b95", "#58bad1"],
      grid: { containLabel: true, top: bars ? 14 : 42, left: 12, right: 18, bottom: 12 },
      tooltip: { trigger: "axis", renderMode: "richText" },
      legend: { show: !bars, top: 0, type: "scroll", textStyle: { color }, pageTextStyle: { color } },
      xAxis: { ...(bars ? { type: "category", data: names.map(label) } : { type: "time", splitNumber: 5 }),
        axisLabel: { color, hideOverlap: true }, axisLine: { lineStyle: { color: line } } },
      yAxis: { type: "value", min: 0, axisLabel: { color }, splitLine: { lineStyle: { color: line } } },
      series: series.map(s => ({ ...s, barMaxWidth: 40, lineStyle: { width: 2 } })),
      }, { notMerge: true });
    }
    paint();
    const changes = new MutationObserver(paint);
    changes.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    return () => changes.disconnect();
  }, [chart, rows, group, bars, title]);
  return <section className="plot"><h2>{title}</h2>
    {!rows?.length && <p>{rows == null ? "该查询不可用" : "所选区间没有样本"}</p>}
    <div ref={host} className="plot-body" hidden={!rows?.length} role="img" aria-label={title} />
  </section>;
}

function Figures({ values }: { values: Record<string, string> }) {
  return <dl className="figures">{Object.entries(values).map(([title, value]) =>
    <div key={title}><dt>{title}</dt><dd>{value}</dd></div>)}</dl>;
}

function Panels({ m, page }: { m: Metrics; page: number }) {
  const total = sum(m, "requests");
  if (page === 0) return <>
    <Figures values={{
      "已结束请求": fmt(total), "完整交付率": ratio(sum(m, "requests", { outcome: "ok" }), total),
      "活跃请求": fmt(sum(m, "active")), "平均耗时（秒）": fmt(sum(m, "average"), 2),
      "P95（秒）": fmt(sum(m, "p95"), 2),
    }} />
    <Chart title="每分钟完成量" rows={m.trafficTrend} group="channel" />
    <Chart title="按入口统计的完成数" rows={m.requests} group="channel" bars />
    <div className="wide"><table><thead><tr><th>渠道</th><th>占比</th><th>完整</th>
      <th>部分</th><th>异常</th><th>取消</th></tr></thead><tbody>
      {keys(m.requests, "channel").map(channel => <tr key={channel}>
        <td>{sources[channel]}</td><td>{ratio(sum(m, "requests", { channel }), total)}</td>
        {["ok","partial","error","cancelled"].map(outcome =>
          <td key={outcome}>{fmt(sum(m, "requests", { channel, outcome }))}</td>)}
      </tr>)}</tbody></table></div>
  </>;
  if (page === 1) return <>
    <Figures values={{
      "输入 Token": fmt(sum(m, "tokens", { kind: "input" })),
      "输出 Token": fmt(sum(m, "tokens", { kind: "output" })),
      "估算费用（USD）": fmt(sum(m, "cost"), 5),
      "压缩节省字符": fmt(sum(m, "saved")),
    }} />
    <Chart title="估算费用趋势（USD / 分钟）" rows={m.costTrend} group="model" />
    <div className="wide"><table><thead><tr><th>模型</th><th>调用轮次</th><th>输入</th>
      <th>输出</th><th>缓存读取 / 输入</th><th>估算 USD</th></tr></thead><tbody>
      {keys(m.calls, "model").filter(model => (sum(m, "calls", { model }) ?? 0) > 0).map(model => {
        const n = (kind: string) => sum(m, "tokens", { model, kind });
        return <tr key={model}><td>{model}</td><td>{fmt(sum(m, "calls", { model }))}</td>
          <td>{fmt(n("input"))}</td><td>{fmt(n("output"))}</td>
          <td>{ratio(n("cache_read"), n("input"))}</td><td>{fmt(sum(m, "cost", { model }), 5)}</td></tr>;
      })}</tbody></table></div>
    <p>只列有调用记录的模型。缓存按 Provider 上报口径；不支持缓存统计的模型不能据此判断命中率。估算费用不是账单。</p>
  </>;
  return <>
    <Figures values={{
      "重规划尝试": fmt(sum(m, "plans", { stage: "attempt" })),
      "补丁合并率": ratio(sum(m, "plans", { stage: "merged" }), sum(m, "plans", { stage: "attempt" })),
      "重规划后完整交付": ratio(sum(m, "recovered", { outcome: "delivered" }), sum(m, "recovered")),
      "重规划 Token（已计入总量）": fmt(sum(m, "extra")),
    }} />
    <Chart title="MAST 分类事件 / 分钟" rows={m.failureTrend} group="category" />
    <Chart title="失败事件分布（非失败请求数）" rows={m.failures} group="category" bars />
    <div className="wide"><table><thead><tr><th>专家</th><th>调用</th><th>失败尝试</th>
      <th>平均秒数</th><th>MAST 事件</th></tr></thead><tbody>
      {keys(m.workers, "agent").map(agent => {
        const n = sum(m, "workers", { agent }), secs = sum(m, "workerTime", { agent });
        return <tr key={agent}><td>{agent}</td><td>{fmt(n)}</td>
          <td>{fmt(sum(m, "workers", { agent, outcome: "error" }))}</td>
          <td>{n && secs != null ? fmt(secs/n, 2) : "—"}</td><td>{fmt(sum(m, "failures", { agent }))}</td></tr>;
      })}</tbody></table></div>
    <p>任务跳过归入 dispatcher，不伪造专家调用。一个请求可能出现多个分类事件。</p>
  </>;
}

function Trace({ api, token, id }: { api: Client; token: string; id: string }) {
  const [spans, setSpans] = useState<Span[] | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const ctrl = new AbortController();
    void api.monitor<Span[]>(`traces/${id}`, token, ctrl.signal).then(setSpans)
      .catch(e => { if (!ctrl.signal.aborted) setError(String(e)); });
    return () => ctrl.abort();
  }, [api, token, id]);
  return <section><h2>链路 · <code>{id}</code></h2>
    {error ? <p role="alert">{error}</p> : !spans ? <p>正在查询 Tempo…</p> :
      !spans.length ? <p>未发现本服务的跨度</p> :
      <ol>{spans.map(s => <li key={s.id}>{s.name} · {fmt(s.ms, 2)} ms
        <small> {s.parent || "根"} → {s.id}</small></li>)}</ol>}
    <p>需要完整跨度属性时，在 Grafana Explore 选择 Tempo，按上面的 Trace ID 查询。</p>
  </section>;
}

function Dashboard({ api, token, revoke }: { api: Client; token: string; revoke: (reason: string) => void }) {
  const [page, show] = useState(0);
  const [range, setRange] = useState("1h");
  const [channel, setChannel] = useState("all");
  const [rev, refresh] = useState(0);
  const [data, setData] = useState<Overview | null>(null);
  const [logs, setLogs] = useState<Entry[]>([]);
  const [error, report] = useState("");
  const [logError, reportLog] = useState("");
  const [traceId, select] = useState("");
  useEffect(() => {
    const ctrl = new AbortController();
    let timer = 0;
    setData(null); setLogs([]); report(""); reportLog(""); select("");
    async function load() {
      const q = new URLSearchParams({ window: range, channel });
      const [overview, events] = await Promise.allSettled([
        api.monitor<Overview>(`overview?${q}`, token, ctrl.signal),
        api.monitor<Entry[]>(`logs?${q}`, token, ctrl.signal),
      ]);
      if (ctrl.signal.aborted) return;
      for (const response of [overview, events]) {
        if (response.status === "rejected" && response.reason instanceof ApiError &&
            [401, 403, 503].includes(response.reason.status)) {
          revoke(response.reason.message);
          return;
        }
      }
      if (overview.status === "fulfilled") { setData(overview.value); report(""); }
      else { setData(null); report(String(overview.reason)); }
      if (events.status === "fulfilled") { setLogs(events.value); reportLog(""); }
      else { setLogs([]); reportLog(String(events.reason)); }
      timer = window.setTimeout(load, 30000);
    }
    void load();
    return () => { ctrl.abort(); window.clearTimeout(timer); };
  }, [api, token, channel, range, rev, revoke]);

  return <>
    <div className="filters">
      <select aria-label="统计窗口" value={range} onChange={e => setRange(e.target.value)}>
        {Object.entries(windows).map(([v, name]) => <option key={v} value={v}>{name}</option>)}
      </select>
      <select aria-label="入口" value={channel} onChange={e => setChannel(e.target.value)}>
        {Object.entries(sources).map(([v, name]) => <option key={v} value={v}>{name}</option>)}
      </select>
      <button onClick={() => refresh(n => n + 1)}><RefreshCw/>刷新</button>
      {data && <small>统计截至 {when(data.end * 1000)} · 30 秒刷新</small>}
    </div>
    <div className="filters monitor-tabs">{pages.map((name, i) => {
      const Icon = icons[i];
      return <button key={name} aria-pressed={page === i} onClick={() => show(i)}><Icon/>{name}</button>;
    })}</div>
    <div className="metrics-page">
    {page !== 3 ? <>
      {error ? <p role="alert">{error}</p> : !data ? <p>正在读取监控数据…</p> : <>
        {data.unavailable.length > 0 && <p role="alert">查询不可用：{data.unavailable.join("、")}</p>}
        {sum(data.metrics, "up") !== 1 && <p role="alert">采集目标离线或尚无样本，不能据此判断健康状态。</p>}
        {data.unavailable.length < Object.keys(data.metrics).length && <Panels m={data.metrics} page={page} />}
      </>}
    </> : <>
      {logError ? <p role="alert">{logError}</p> : !logs.length && <p>当前窗口暂无完成日志。</p>}
      <div className="wide"><table><thead><tr><th>时间</th><th>入口</th><th>结果</th>
        <th>耗时 ms</th><th>追踪</th></tr></thead><tbody>
        {logs.map((e,i) => <tr key={`${e.at}:${i}`}><td>{when(e.at)}</td>
          <td>{sources[e.channel]}</td><td>{e.outcome}</td><td>{e.ms}</td><td>
            {e.trace_id ? <button onClick={() => select(e.trace_id)}>查看链路</button> : "未采集"}
          </td></tr>)}</tbody></table></div>
      {traceId && <Trace key={traceId} id={traceId} api={api} token={token} />}
    </>}
    </div>
  </>;
}

export default function Monitor({ api }: { api: Client }) {
  const [token, setToken] = useState("");
  const [error, setError] = useState("");
  const revoke = useCallback((reason: string) => { setError(reason); setToken(""); }, []);
  return <section className="monitor">
    <div className="filters monitor-title"><ChartNoAxesCombined/><h1>监控中心</h1>
      <div className="grow"/>
      <a href="http://127.0.0.1:3000/explore" target="_blank" rel="noopener noreferrer">
        Grafana Explore<ArrowUpRight size={15}/></a>
      {token && <button onClick={() => revoke("")}>退出监控</button>}</div>
    {token ? <Dashboard api={api} token={token} revoke={revoke} /> :
      <form onSubmit={e => {
        e.preventDefault();
        setError("");
        setToken(String(new FormData(e.currentTarget).get("reader") ?? "").trim());
      }}>
        <LockKeyhole/><h2>验证只读权限</h2>
        <p>使用桌面服务配置的 <code>PC_MONITOR_READ_TOKEN</code>，不是工作台配对码或模型密钥。</p>
        <label htmlFor="reader">监控只读授权码</label>
        <div className="password"><KeyRound/>
          <input id="reader" name="reader" type="password" required autoComplete="off" placeholder="输入只读授权码" />
        </div>
        {error && <p role="alert">{error}</p>}
        <button type="submit" className="primary">读取监控</button>
      </form>}
  </section>;
}
